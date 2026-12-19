"""Edits one chosen shell surface; verifies actual triangles before export."""
from dataclasses import dataclass
from pathlib import Path
import struct

import numpy as np
import vtk

from geometry import Moon, RaySampler, blend, compose_tones, polydata


def integration_method(value="inside"):
    if value not in ("inside", "outside"):
        raise ValueError("Neplatná metoda integrace. Zvol inside nebo outside.")
    return value


@dataclass
class Result:
    points: np.ndarray
    thickness: np.ndarray
    stats: dict


def edge_crossings(directions, moving, fixed):
    """Sample where radial interpolation changes triangle on both walls at once.

    An edge projects to the shorter great-circle arc between its endpoint directions.
    Arc midpoints and half-angle chord radii give conservative search balls. Bucket
    by radius so that a few long edges at the collar do not inflate every query.
    """
    from scipy.spatial import cKDTree

    def dot(u, v):
        return np.einsum('ij,ij->i', u, v)

    def bounds(edges):
        a, b = directions[edges[:, 0]], directions[edges[:, 1]]
        center = a + b
        center /= np.linalg.norm(center, axis=1, keepdims=True)
        return center, np.linalg.norm(a - center, axis=1)

    if not len(moving) or not len(fixed):
        return np.empty((0, 3))
    mid, radii = bounds(moving)
    other_mid, other_radii = bounds(fixed)
    buckets = np.frexp(other_radii)[1]
    result = []
    for bucket in np.unique(buckets):
        ids = np.flatnonzero(buckets == bucket)
        tree = cKDTree(other_mid[ids])
        limit = other_radii[ids].max()
        for start in range(0, len(mid), 4096):
            part = slice(start, start + 4096)
            near = tree.query_ball_point(mid[part], radii[part] + limit)
            count = np.fromiter(map(len, near), dtype=int)
            if not count.any():
                continue
            left = np.repeat(moving[part], count, axis=0)
            right = fixed[ids[np.concatenate(near).astype(int)]]
            a, b = directions[left[:, 0]], directions[left[:, 1]]
            c, d = directions[right[:, 0]], directions[right[:, 1]]
            # Strict opposite sides exclude endpoints already probed as vertices.
            n, m = np.cross(a, b), np.cross(c, d)
            ca, cb = dot(m, a), dot(m, b)
            keep = (ca * cb < 0) & (dot(n, c) * dot(n, d) < 0)
            if keep.any():
                hits = a[keep] + (b[keep] - a[keep]) * (ca[keep] / (ca[keep] - cb[keep]))[:, None]
                result.append(hits / np.linalg.norm(hits, axis=1, keepdims=True))
    return np.concatenate(result) if result else np.empty((0, 3))


class Engine(Moon):
    def __init__(self, filename, atlas_width=320):
        super().__init__(filename, atlas_width)
        relative = self.points.astype(float) - self.center
        self.radii = np.linalg.norm(relative, axis=1)
        self.directions = relative / self.radii[:, None]
        self.inner_r, self.outer_r = self.rays.radii(self.directions)
        self.wall = self.outer_r - self.inner_r
        self.shell = self.shell_weight(self.inner_r, self.outer_r)
        self.editable = np.zeros(len(self.points), dtype=bool)
        self.editable[self.interior] = True
        self.editable &= (self.shell >= 0.999) & (np.abs(self.inner_r - self.radii) < 0.0002)
        self.editable_outer = np.zeros(len(self.points), dtype=bool)
        self.editable_outer[self.outward] = True
        self.editable_outer &= (self.shell >= .999) & (np.abs(self.outer_r - self.radii) < .0002)
        self.wall_display = np.nan_to_num(self.wall, nan=self.maximum).astype(np.float32)
        self.original = Result(self.points, self.wall_display, {})

    def constrain(self, points, changed, probe, placement, method="inside"):
        """Project sampled wall constraints onto editable inverse vertex radii.

        Uncovered vertices have zero capacity, so the solver cannot spread the
        edit into transparent areas. Infeasible constraints fail validation.
        """
        face_ids = np.full(len(probe), -1, dtype=np.int64)
        inner, outer = self.rays.radii(probe, **{"outer_faces" if method == "outside" else "inner_faces": face_ids})
        keep = (face_ids >= 0) & np.isfinite(inner) & (self.shell_weight(inner, outer) >= .999)
        ids = self.faces[face_ids[keep]]
        inner, outer = inner[keep], outer[keep]
        surface = outer if method == "outside" else inner
        hit = self.center + probe[keep] * surface[:, None]
        a, b, c = np.moveaxis(self.points[ids].astype(float), 1, 0)
        u, v, w = b-a, c-a, hit-a
        uu = np.einsum('ij,ij->i', u, u)
        uv = np.einsum('ij,ij->i', u, v)
        vv = np.einsum('ij,ij->i', v, v)
        wu = np.einsum('ij,ij->i', w, u)
        wv = np.einsum('ij,ij->i', w, v)
        denominator = uu*vv-uv*uv
        valid = (denominator > 1e-18) & np.any(changed[ids], axis=1)
        second = (wu[valid]*vv[valid]-wv[valid]*uv[valid])/denominator[valid]
        third = (wv[valid]*uu[valid]-wu[valid]*uv[valid])/denominator[valid]
        weights = np.clip(np.column_stack([1-second-third, second, third]), 0, 1)
        weights /= weights.sum(axis=1, keepdims=True)
        ids, inner, outer = ids[valid], inner[valid], outer[valid]
        scale = np.ones(len(points))
        scale[changed] = self.radii[changed] / np.linalg.norm(points[changed]-self.center, axis=1)
        low, high = np.ones_like(scale), np.ones_like(scale)
        if method == "outside":
            low[changed] = self.radii[changed] / (self.inner_r[changed]+placement.max_mm)
            high[changed] = self.radii[changed] / (self.inner_r[changed]+placement.min_mm)
        else:
            low[changed] = self.radii[changed] / (self.outer_r[changed]-placement.min_mm)
            high[changed] = self.radii[changed] / (self.outer_r[changed]-placement.max_mm)
        if placement.add_mm:
            # Positive relief must not cross the original wall, even during correction.
            if method == "outside":
                high[changed] = np.minimum(high[changed], 1.)
                low = np.minimum(low, high)
            else:
                low[changed] = np.maximum(low[changed], 1.)
                high = np.maximum(low, high)
        scale = np.clip(scale, low, high)
        margin = min(.005, (placement.max_mm-placement.min_mm)*.05)
        if method == "outside":
            lower = outer/(inner+placement.max_mm-margin)
            upper = outer/(inner+placement.min_mm+margin)
        else:
            lower = inner/(outer-placement.min_mm-margin)
            upper = inner/(outer-placement.max_mm+margin)
        for _ in range(80):
            factors = scale[ids]
            denominator = np.einsum('ij,ij->i', weights, factors)
            increase, decrease = np.zeros_like(scale), np.zeros_like(scale)
            for mask, capacity, need, target in (
                (denominator<lower, high, lower-denominator, increase),
                (denominator>upper, low, denominator-upper, decrease),
            ):
                vertices = ids[mask]
                room = np.abs(capacity[vertices]-factors[mask])
                available = np.einsum('ij,ij->i', weights[mask], room)
                fraction = np.clip(need[mask]/np.maximum(available,1e-12),0,1)
                np.maximum.at(target, vertices, room*fraction[:,None])
            delta = increase-decrease
            if not len(delta) or np.max(np.abs(delta))<1e-10:
                break
            scale = np.clip(scale+delta,low,high)
        points[changed] = self.center + self.directions[changed]*(self.radii[changed]/scale[changed])[:,None]
        return points

    def calculate(self, motif, placement, method="inside"):
        return self.calculate_layers([(motif, placement)], placement, method)

    def calculate_layers(self, layers, placement, method="inside"):
        method = integration_method(method)
        tone = compose_tones(self.directions, self.radius, layers)
        editable = self.editable_outer if method == "outside" else self.editable
        channel = 0 if placement.add_mm else 1
        changed = editable & (tone[:, channel] > 1e-8)
        ids = np.flatnonzero(changed)
        points = self.points.copy()
        if len(ids):
            after = blend(self.wall[ids], tone[ids], placement)
            new_r = self.radii[ids] + (1 if method == "outside" else -1) * (after - self.wall[ids])
            if np.any(new_r <= 0):
                raise ValueError("Úprava by protlačila stěnu středem koule.")
            points[ids] = self.center + self.directions[ids] * new_r[:, None]

        faces_changed = np.any(changed[self.faces], axis=1)
        before_tri = self.points[self.faces[faces_changed]].astype(float)
        extra = before_tri.mean(axis=1)-self.center
        extra /= np.maximum(np.linalg.norm(extra,axis=1,keepdims=True),1e-12)
        if len(ids):
            # Each edge of a closed oriented mesh occurs once in each direction.
            start = self.faces.ravel()
            end = np.roll(self.faces, -1, axis=1).ravel()
            edges = np.column_stack((start[start < end], end[start < end]))
            moving = edges[changed[edges].any(axis=1)]
            opposite = np.zeros(len(points), dtype=bool)
            opposite[self.interior if method == "outside" else self.outward] = True
            fixed = edges[opposite[edges].any(axis=1)]
            crossings = edge_crossings(self.directions, moving, fixed)
            extra = np.concatenate([extra, crossings])
        probe = np.concatenate([self.directions, self._atlas_rays[0], extra])
        extra_inner, extra_outer = self.rays.radii(extra)
        source_inner = np.concatenate([self.inner_r, self._atlas_rays[1], extra_inner])
        source_outer = np.concatenate([self.outer_r, self._atlas_rays[2], extra_outer])
        if len(ids):
            points = self.constrain(points,changed,probe,placement,method)
        # Exact array identity outside selected editable alpha and on the opposite wall.
        assert np.array_equal(points[~changed], self.points[~changed])
        after_tri = points[self.faces[faces_changed]].astype(float)
        old_normal = np.cross(before_tri[:, 1] - before_tri[:, 0], before_tri[:, 2] - before_tri[:, 0])
        new_normal = np.cross(after_tri[:, 1] - after_tri[:, 0], after_tri[:, 2] - after_tri[:, 0])
        # A relief slope can legitimately rotate its normal by over 90 degrees.
        # The signed radial orientation, rather than the old/new normal dot
        # product, detects an actual fold of the selected star-shaped surface.
        old_sign = np.einsum('ij,ij->i', old_normal, before_tri.mean(axis=1) - self.center)
        new_sign = np.einsum('ij,ij->i', new_normal, after_tri.mean(axis=1) - self.center)
        if np.any(old_sign * new_sign <= 0) or np.any(np.linalg.norm(new_normal, axis=1) < 1e-10):
            raise ValueError("Úprava obrací nebo zplošťuje trojúhelníky. Sniž sílu motivu nebo rozsah tloušťky.")

        rays = RaySampler(polydata(points, self.faces), self.center, float(np.linalg.norm(points-self.center, axis=1).max()) * 1.15)
        # Validate actual triangles, not the target texture. Include all original
        # vertex directions, atlas rays, modified face centroids and projected edge crossings.
        inner, outer = rays.radii(probe)
        measured = outer - inner
        coverage = compose_tones(probe, self.radius, layers)[:, channel]
        # Limits concern the spherical body only; the mounting collar is fixed.
        # Body membership belongs to the source. Reclassifying it after a thick
        # edit could silently exclude the very samples we need to validate.
        body = self.shell_weight(source_inner, source_outer) >= 0.999
        affected = (coverage > 1e-8) & body
        # Compare missing intersections against the source before calling them
        # new defects: source vertex-aligned rays may already be ambiguous.
        ambiguous = (coverage > 1e-8) & ~np.isfinite(measured)
        invalid = ambiguous.copy()
        if ambiguous.any():
            invalid[ambiguous] = np.isfinite(source_inner[ambiguous])
        outside = affected & ((measured < placement.min_mm - 0.015) |
                              (measured > placement.max_mm + 0.015))
        old_outside = (coverage <= 1e-8) & body & ((measured < placement.min_mm - 0.015) |
                                                (measured > placement.max_mm + 0.015))
        samples = measured[affected]
        stats = {
            'edited_vertices': int(np.count_nonzero(np.any(points != self.points, axis=1))),
            'samples': int(affected.sum()), 'outside': int(outside.sum()),
            'invalid': int(invalid.sum()), 'untouched_outside': int(old_outside.sum()),
            'source_ambiguous': int(ambiguous.sum()-invalid.sum()),
            'min_mm': float(samples.min()) if len(samples) else None,
            'max_mm': float(samples.max()) if len(samples) else None,
            'exportable': not bool(outside.any() or invalid.any()),
            'repairs': self.repairs, 'integration_method': method,
        }
        return Result(points, np.nan_to_num(measured[:len(points)], nan=self.maximum).astype(np.float32), stats)

    def binary(self, result=None):
        result = result or self.original
        return b''.join([
            struct.pack('<II', len(self.points), len(self.faces)),
            np.asarray(result.points - self.center, dtype='<f4').tobytes(),
            np.asarray(self.faces, dtype='<u4').tobytes(),
            np.asarray(result.thickness, dtype='<f4').tobytes(),
            np.asarray(self.shell, dtype='<f4').tobytes(),
        ])

    def write(self, destination: Path, result: Result):
        if not result.stats.get('exportable'):
            raise ValueError("Export blokován: ověřené vzorky upravené stěny jsou mimo meze nebo neplatné.")
        writer = vtk.vtkSTLWriter()
        writer.SetInputData(polydata(result.points, self.faces))
        writer.SetFileTypeToBinary()
        writer.SetFileName(str(destination))
        if writer.Write() != 1:
            raise OSError("Zápis STL selhal.")
