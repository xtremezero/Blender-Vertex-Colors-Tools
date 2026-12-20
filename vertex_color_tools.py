bl_info = {
    "name": "Vertex Color Tools",
    "author": "M.Eltawil (XtremeZero)",
    "version": (1, 0, 0),
    "blender": (3, 2, 0),
    "location": "View3D > Sidebar > VC Tools",
    "description": "Select, split, and decimate meshes using Color Attributes",
    "category": "Mesh",
}

import bpy
import bmesh
import math
from collections import deque


# ---------------------------------------------------------------------------
# Shared Color Attribute helpers
# ---------------------------------------------------------------------------

def get_active_color_attr(mesh):
    return mesh.color_attributes.active_color or mesh.color_attributes.active


def get_bmesh_color_layer(bm, color_attr):
    name = color_attr.name
    if color_attr.domain == 'POINT':
        layers = (
            bm.verts.layers.float_color
            if color_attr.data_type == 'FLOAT_COLOR'
            else bm.verts.layers.color
        )
    elif color_attr.domain == 'CORNER':
        layers = (
            bm.loops.layers.float_color
            if color_attr.data_type == 'FLOAT_COLOR'
            else bm.loops.layers.color
        )
    else:
        return None
    return layers.get(name)


def avg_colors(colors):
    count = len(colors)
    if count == 0:
        return None
    return (
        sum(c[0] for c in colors) / count,
        sum(c[1] for c in colors) / count,
        sum(c[2] for c in colors) / count,
        sum(c[3] for c in colors) / count,
    )


def get_element_color(elem, layer, domain):
    if domain == 'POINT':
        if isinstance(elem, bmesh.types.BMVert):
            c = elem[layer]
            return (c[0], c[1], c[2], c[3])
        return avg_colors([v[layer] for v in elem.verts])
    else:
        if isinstance(elem, bmesh.types.BMFace):
            return avg_colors([l[layer] for l in elem.loops])
        return avg_colors([l[layer] for l in elem.link_loops])


def get_face_color(face, layer, domain):
    elems = face.verts if domain == 'POINT' else face.loops
    return avg_colors([e[layer] for e in elems]) or (0.0, 0.0, 0.0, 1.0)


def color_distance(c1, c2, use_alpha=False):
    dr = c1[0] - c2[0]
    dg = c1[1] - c2[1]
    db = c1[2] - c2[2]
    if use_alpha:
        da = c1[3] - c2[3]
        return math.sqrt(dr * dr + dg * dg + db * db + da * da)
    return math.sqrt(dr * dr + dg * dg + db * db)


def rgba_to_hex(color):
    def ch(v):
        return max(0, min(255, int(round(v * 255.0))))
    return f"{ch(color[0]):02X}{ch(color[1]):02X}{ch(color[2]):02X}"


def edge_is_same_color(edge, face_colors, layer, domain, threshold, use_alpha):
    linked = edge.link_faces
    if len(linked) != 2:
        return False

    f0, f1 = linked[0], linked[1]
    if color_distance(face_colors[f0.index], face_colors[f1.index], use_alpha) > threshold:
        return False

    if domain == 'CORNER':
        for v in edge.verts:
            l0 = next((l for l in f0.loops if l.vert == v), None)
            l1 = next((l for l in f1.loops if l.vert == v), None)
            if l0 is not None and l1 is not None:
                if color_distance(l0[layer], l1[layer], use_alpha) > threshold:
                    return False

    return True


def count_islands_after_split(bm, split_edge_set):
    visited = set()
    islands = 0
    for f in bm.faces:
        if f in visited:
            continue
        islands += 1
        queue = deque([f])
        visited.add(f)
        while queue:
            cur = queue.popleft()
            for e in cur.edges:
                if e in split_edge_set:
                    continue
                for nf in e.link_faces:
                    if nf not in visited:
                        visited.add(nf)
                        queue.append(nf)
    return islands


def cluster_faces_by_color(face_colors, threshold, use_alpha):
    seeds = []
    color_cache = {}
    group_ids = []

    for col in face_colors:
        key = tuple(round(c, 4) for c in col)
        if key in color_cache:
            group_ids.append(color_cache[key])
            continue

        best_gid = -1
        best_dist = threshold
        for gid, seed in enumerate(seeds):
            d = color_distance(col, seed, use_alpha)
            if d <= best_dist:
                best_dist = d
                best_gid = gid

        if best_gid == -1:
            best_gid = len(seeds)
            seeds.append(col)

        color_cache[key] = best_gid
        group_ids.append(best_gid)

    return group_ids, seeds


# ---------------------------------------------------------------------------
# Operator 1: Select Same Vertex Color
# ---------------------------------------------------------------------------

class MESH_OT_select_same_vertex_color(bpy.types.Operator):
    """Select mesh elements with the same vertex color as the active/selected element(s)"""
    bl_idname = "mesh.select_same_vertex_color"
    bl_label = "Select Same Vertex Color"
    bl_options = {'REGISTER', 'UNDO'}

    difference_ratio: bpy.props.FloatProperty(
        name="Difference Ratio",
        description="Allowed color difference (0.0 = exact match, 1.0 = full color range)",
        default=0.05,
        min=0.0,
        max=1.0,
        subtype='FACTOR',
    )

    source_mode: bpy.props.EnumProperty(
        name="Source",
        items=[
            ('ACTIVE', "Active Only", "Match only the active element's color"),
            ('SELECTED', "All Selected", "Match the color of any selected element"),
        ],
        default='SELECTED',
    )

    use_alpha: bpy.props.BoolProperty(
        name="Include Alpha",
        default=False,
    )

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH' and context.mode == 'EDIT_MESH'

    def execute(self, context):
        mesh = context.active_object.data
        color_attr = get_active_color_attr(mesh)
        if color_attr is None:
            self.report({'WARNING'}, "No active Color Attribute found on the mesh.")
            return {'CANCELLED'}

        bm = bmesh.from_edit_mesh(mesh)
        layer = get_bmesh_color_layer(bm, color_attr)
        if layer is None:
            self.report({'WARNING'}, f"Could not access Color Attribute '{color_attr.name}'.")
            return {'CANCELLED'}

        domain = color_attr.domain

        if 'FACE' in bm.select_mode:
            elem_type = bmesh.types.BMFace
            elements = [f for f in bm.faces if not f.hide]
        elif 'EDGE' in bm.select_mode:
            elem_type = bmesh.types.BMEdge
            elements = [e for e in bm.edges if not e.hide]
        else:
            elem_type = bmesh.types.BMVert
            elements = [v for v in bm.verts if not v.hide]

        ref_set = set()
        if self.source_mode == 'ACTIVE':
            active = bm.select_history.active
            if not isinstance(active, elem_type):
                self.report({'WARNING'}, "No active element found matching the current selection mode.")
                return {'CANCELLED'}
            col = get_element_color(active, layer, domain)
            if col is None:
                self.report({'WARNING'}, "Active element has no color data.")
                return {'CANCELLED'}
            ref_set.add(tuple(round(c, 5) for c in col))
        else:
            for elem in elements:
                if elem.select:
                    col = get_element_color(elem, layer, domain)
                    if col is not None:
                        ref_set.add(tuple(round(c, 5) for c in col))
            if not ref_set:
                self.report({'WARNING'}, "No selected elements with color data.")
                return {'CANCELLED'}

        ref_colors = list(ref_set)
        threshold = self.difference_ratio * (2.0 if self.use_alpha else math.sqrt(3.0))

        matches = []
        for elem in elements:
            col = get_element_color(elem, layer, domain)
            if col is None:
                continue
            if any(color_distance(col, ref, self.use_alpha) <= threshold for ref in ref_colors):
                matches.append(elem)

        for v in bm.verts:
            v.select = False
        for e in bm.edges:
            e.select = False
        for f in bm.faces:
            f.select = False

        for elem in matches:
            elem.select_set(True)

        bm.select_flush_mode()
        bmesh.update_edit_mesh(mesh)

        self.report({'INFO'}, f"Selected {len(matches)} matching elements.")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Operator 2: Split Mesh by Vertex Color
# ---------------------------------------------------------------------------

class MESH_OT_split_by_vertex_color(bpy.types.Operator):
    """Split a mesh based on its active Color Attribute"""
    bl_idname = "mesh.split_by_vertex_color"
    bl_label = "Split Mesh by Vertex Color"
    bl_options = {'REGISTER', 'UNDO'}

    difference_ratio: bpy.props.FloatProperty(
        name="Difference Ratio",
        default=0.1,
        min=0.0,
        max=1.0,
        subtype='FACTOR',
    )

    split_mode: bpy.props.EnumProperty(
        name="Mode",
        items=[
            ('SEPARATE_GROUPS', "Color Groups (Objects)", "One object per color group"),
            ('SEPARATE_ISLANDS', "Color Islands (Objects)", "Separate each contiguous color region into an object"),
            ('SPLIT_EDGES', "Split Edges Only", "Keep one object and disconnect edges across color boundaries"),
        ],
        default='SEPARATE_GROUPS',
    )

    use_alpha: bpy.props.BoolProperty(name="Include Alpha", default=False)
    keep_original: bpy.props.BoolProperty(name="Keep Original", default=False)
    max_objects: bpy.props.IntProperty(name="Max Objects", default=100, min=2, max=2000)

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH'

    def execute(self, context):
        orig_obj = context.active_object

        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')

        mesh = orig_obj.data
        color_attr = get_active_color_attr(mesh)
        if color_attr is None:
            self.report({'WARNING'}, "No active Color Attribute found on the mesh.")
            return {'CANCELLED'}

        bm = bmesh.new()
        bm.from_mesh(mesh)
        bm.faces.ensure_lookup_table()
        bm.edges.ensure_lookup_table()
        bm.faces.index_update()

        layer = get_bmesh_color_layer(bm, color_attr)
        if layer is None or len(bm.faces) == 0:
            bm.free()
            self.report({'WARNING'}, "Color Attribute missing or mesh has no faces.")
            return {'CANCELLED'}

        domain = color_attr.domain
        threshold = self.difference_ratio * (2.0 if self.use_alpha else math.sqrt(3.0))
        face_colors = [get_face_color(f, layer, domain) for f in bm.faces]

        if self.split_mode in {'SPLIT_EDGES', 'SEPARATE_ISLANDS'}:
            edges_to_split = []
            for e in bm.edges:
                linked = e.link_faces
                if len(linked) < 2:
                    continue
                ref_col = face_colors[linked[0].index]
                if any(
                    color_distance(ref_col, face_colors[nf.index], self.use_alpha) > threshold
                    for nf in linked[1:]
                ):
                    edges_to_split.append(e)

            if not edges_to_split:
                bm.free()
                self.report({'INFO'}, "No color boundaries found for this Difference Ratio.")
                return {'FINISHED'}

            if self.split_mode == 'SEPARATE_ISLANDS':
                island_count = count_islands_after_split(bm, set(edges_to_split))
                if island_count > self.max_objects:
                    bm.free()
                    self.report(
                        {'WARNING'},
                        f"Would create {island_count} objects (limit: {self.max_objects})."
                    )
                    return {'CANCELLED'}

            bmesh.ops.split_edges(bm, edges=edges_to_split)

            if self.split_mode == 'SPLIT_EDGES':
                bm.to_mesh(mesh)
                bm.free()
                mesh.update()
                self.report({'INFO'}, f"Split {len(edges_to_split)} boundary edges.")
                return {'FINISHED'}

            target_obj = orig_obj
            if self.keep_original:
                target_obj = orig_obj.copy()
                target_obj.data = orig_obj.data.copy()
                target_obj.name = f"{orig_obj.name}_Split"
                for col in (orig_obj.users_collection or [context.collection]):
                    col.objects.link(target_obj)
                orig_obj.hide_set(True)

            bm.to_mesh(target_obj.data)
            bm.free()
            target_obj.data.update()

            bpy.ops.object.select_all(action='DESELECT')
            target_obj.select_set(True)
            context.view_layer.objects.active = target_obj

            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_all(action='SELECT')
            bpy.ops.mesh.separate(type='LOOSE')
            bpy.ops.object.mode_set(mode='OBJECT')

            self.report({'INFO'}, f"Separated mesh into {len(context.selected_objects)} color islands.")
            return {'FINISHED'}

        group_ids, seeds = cluster_faces_by_color(face_colors, threshold, self.use_alpha)
        bm.free()

        num_groups = len(seeds)
        if num_groups <= 1:
            self.report({'INFO'}, "All faces belong to a single color group for this Difference Ratio.")
            return {'FINISHED'}

        if num_groups > self.max_objects:
            self.report(
                {'WARNING'},
                f"Would create {num_groups} objects (limit: {self.max_objects})."
            )
            return {'CANCELLED'}

        collections = list(orig_obj.users_collection) or [context.collection]
        new_objects = []

        for gid, seed_col in enumerate(seeds):
            new_obj = orig_obj.copy()
            new_mesh = mesh.copy()
            new_obj.data = new_mesh
            new_obj.name = f"{orig_obj.name}_#{rgba_to_hex(seed_col)}"
            for col in collections:
                col.objects.link(new_obj)

            bm_part = bmesh.new()
            bm_part.from_mesh(new_mesh)
            bm_part.faces.ensure_lookup_table()

            faces_to_remove = [f for i, f in enumerate(bm_part.faces) if group_ids[i] != gid]
            if faces_to_remove:
                bmesh.ops.delete(bm_part, geom=faces_to_remove, context='FACES')

            loose_verts = [v for v in bm_part.verts if not v.link_faces]
            if loose_verts:
                bmesh.ops.delete(bm_part, geom=loose_verts, context='VERTS')

            bm_part.to_mesh(new_mesh)
            bm_part.free()
            new_mesh.update()
            new_objects.append(new_obj)

        bpy.ops.object.select_all(action='DESELECT')
        for obj in new_objects:
            obj.select_set(True)
        context.view_layer.objects.active = new_objects[0]

        if self.keep_original:
            orig_obj.hide_set(True)
        else:
            bpy.data.objects.remove(orig_obj, do_unlink=True)

        self.report({'INFO'}, f"Split mesh into {num_groups} color group objects.")
        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Operator 3: Decimate by Vertex Color
# ---------------------------------------------------------------------------

class MESH_OT_decimate_by_vertex_color(bpy.types.Operator):
    """Decimate a mesh while preserving boundaries defined by its active Color Attribute"""
    bl_idname = "mesh.decimate_by_vertex_color"
    bl_label = "Decimate by Vertex Color"
    bl_options = {'REGISTER', 'UNDO'}

    method: bpy.props.EnumProperty(
        name="Method",
        items=[
            ('DISSOLVE', "Dissolve Interior", "Merge interior edges/verts where color change is within Allowed Change"),
            ('COLLAPSE', "Collapse (Preserve Borders)", "Use Decimate modifier locked at color boundaries"),
        ],
        default='DISSOLVE',
    )

    allowed_change: bpy.props.FloatProperty(
        name="Allowed Change",
        default=0.05,
        min=0.0,
        max=1.0,
        subtype='FACTOR',
    )

    max_angle: bpy.props.FloatProperty(
        name="Max Angle",
        default=math.radians(30.0),
        min=0.0,
        max=math.pi,
        subtype='ANGLE',
    )

    collapse_ratio: bpy.props.FloatProperty(
        name="Collapse Ratio",
        default=0.5,
        min=0.0,
        max=1.0,
        subtype='FACTOR',
    )

    use_alpha: bpy.props.BoolProperty(name="Include Alpha", default=False)
    preserve_uvs: bpy.props.BoolProperty(name="Preserve UVs", default=True)
    triangulate_after: bpy.props.BoolProperty(name="Triangulate After", default=False)
    apply_modifier: bpy.props.BoolProperty(name="Apply Modifier", default=True)

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == 'MESH'

    def execute(self, context):
        obj = context.active_object
        mesh = obj.data

        if context.mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')

        color_attr = get_active_color_attr(mesh)
        if color_attr is None:
            self.report({'WARNING'}, "No active Color Attribute found on the mesh.")
            return {'CANCELLED'}

        before_faces = len(mesh.polygons)
        if before_faces == 0:
            self.report({'WARNING'}, "Mesh has no faces to decimate.")
            return {'CANCELLED'}

        threshold = self.allowed_change * (2.0 if self.use_alpha else math.sqrt(3.0))
        domain = color_attr.domain

        bm = bmesh.new()
        bm.from_mesh(mesh)
        bm.faces.ensure_lookup_table()
        bm.edges.ensure_lookup_table()
        bm.verts.ensure_lookup_table()
        bm.faces.index_update()
        bm.verts.index_update()

        layer = get_bmesh_color_layer(bm, color_attr)
        if layer is None:
            bm.free()
            self.report({'WARNING'}, f"Could not access Color Attribute '{color_attr.name}'.")
            return {'CANCELLED'}

        face_colors = [get_face_color(f, layer, domain) for f in bm.faces]

        same_color_edges = {
            e for e in bm.edges
            if edge_is_same_color(e, face_colors, layer, domain, threshold, self.use_alpha)
        }

        interior_verts = []
        for v in bm.verts:
            if v.is_boundary or not v.link_faces:
                continue
            if not all(e in same_color_edges for e in v.link_edges):
                continue
            ref_c = face_colors[v.link_faces[0].index]
            if all(
                color_distance(ref_c, face_colors[f.index], self.use_alpha) <= threshold
                for f in v.link_faces[1:]
            ):
                interior_verts.append(v)

        if self.method == 'DISSOLVE':
            if not same_color_edges and not interior_verts:
                bm.free()
                self.report({'INFO'}, "No same-color interior geometry found within Allowed Change.")
                return {'FINISHED'}

            delimit = {'MATERIAL', 'SEAM', 'SHARP'}
            if self.preserve_uvs:
                delimit.add('UV')

            bmesh.ops.dissolve_limit(
                bm,
                angle_limit=self.max_angle,
                use_dissolve_boundaries=False,
                verts=interior_verts,
                edges=list(same_color_edges),
                delimit=delimit,
            )

            if self.triangulate_after and len(bm.faces) > 0:
                bmesh.ops.triangulate(bm, faces=bm.faces[:])

            bm.to_mesh(mesh)
            bm.free()
            mesh.update()

            after_faces = len(mesh.polygons)
            reduced_pct = ((before_faces - after_faces) / before_faces) * 100.0 if before_faces else 0.0
            self.report({'INFO'}, f"Faces: {before_faces} -> {after_faces} ({reduced_pct:.1f}% reduced).")
            return {'FINISHED'}

        interior_indices = {v.index for v in interior_verts}
        bm.free()

        if self.apply_modifier and mesh.users > 1:
            self.report({'WARNING'}, "Mesh data is shared by multiple objects. Make it single-user first.")
            return {'CANCELLED'}

        vg_name = "_VC_Decimate_Mask"
        vg = obj.vertex_groups.get(vg_name) or obj.vertex_groups.new(name=vg_name)
        vg.add(list(range(len(mesh.vertices))), 0.0, 'REPLACE')
        if interior_indices:
            vg.add(list(interior_indices), 1.0, 'REPLACE')

        mod_name = "Decimate_By_VC"
        mod = obj.modifiers.get(mod_name)
        if mod is None or mod.type != 'DECIMATE':
            mod = obj.modifiers.new(name=mod_name, type='DECIMATE')

        mod.decimate_type = 'COLLAPSE'
        mod.ratio = self.collapse_ratio
        mod.vertex_group = vg.name
        mod.vertex_group_factor = 1.0
        mod.invert_vertex_group = False

        if self.apply_modifier:
            bpy.ops.object.modifier_apply(modifier=mod.name)
            obj.vertex_groups.remove(vg)
            after_faces = len(mesh.polygons)
            reduced_pct = ((before_faces - after_faces) / before_faces) * 100.0 if before_faces else 0.0
            self.report({'INFO'}, f"Faces: {before_faces} -> {after_faces} ({reduced_pct:.1f}% reduced).")
        else:
            self.report(
                {'INFO'},
                f"Added '{mod.name}' with {len(interior_indices)} interior vertices unlocked."
            )

        return {'FINISHED'}


# ---------------------------------------------------------------------------
# Sidebar Panel (N-Panel > VC Tools)
# ---------------------------------------------------------------------------

class VIEW3D_PT_vertex_color_tools(bpy.types.Panel):
    bl_label = "Vertex Color Tools"
    bl_idname = "VIEW3D_PT_vertex_color_tools"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'VC Tools'

    def draw(self, context):
        layout = self.layout
        obj = context.active_object

        if obj is None or obj.type != 'MESH':
            layout.label(text="Select a mesh object.", icon='INFO')
            return

        color_attr = get_active_color_attr(obj.data)
        if color_attr is None:
            layout.label(text="No active Color Attribute.", icon='ERROR')
            return

        layout.label(text=f"Active: {color_attr.name} ({color_attr.domain})", icon='COLOR')
        layout.separator()

        col = layout.column(align=True)
        row = col.row(align=True)
        row.enabled = (context.mode == 'EDIT_MESH')
        row.operator("mesh.select_same_vertex_color", icon='RESTRICT_SELECT_OFF')
        if context.mode != 'EDIT_MESH':
            col.label(text="(Switch to Edit Mode to select)", icon='INFO')

        col.separator()
        col.operator("mesh.split_by_vertex_color", icon='MOD_EXPLODE')
        col.operator("mesh.decimate_by_vertex_color", icon='MOD_DECIM')


CLASSES = (
    MESH_OT_select_same_vertex_color,
    MESH_OT_split_by_vertex_color,
    MESH_OT_decimate_by_vertex_color,
    VIEW3D_PT_vertex_color_tools,
)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    try:
        unregister()
    except RuntimeError:
        pass
    register()
