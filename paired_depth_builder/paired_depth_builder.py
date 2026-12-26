import json
import math
import os
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from krita import Extension, Krita, Selection

try:
    from PyQt6.QtCore import QEvent, QTimer, Qt
    from PyQt6.QtGui import QCursor, QImage, QPainter
    from PyQt6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QFileDialog,
        QFormLayout,
        QHBoxLayout,
        QLabel,
        QMessageBox,
        QPushButton,
        QSlider,
        QStackedWidget,
        QSpinBox,
        QVBoxLayout,
        QWidget,
    )
except ImportError:
    from PyQt5.QtCore import QEvent, QTimer, Qt
    from PyQt5.QtGui import QCursor, QImage, QPainter
    from PyQt5.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QFileDialog,
        QFormLayout,
        QHBoxLayout,
        QLabel,
        QMessageBox,
        QPushButton,
        QSlider,
        QStackedWidget,
        QSpinBox,
        QVBoxLayout,
        QWidget,
    )


SUPPORTED_EXTENSIONS = {
    ".bmp",
    ".jpg",
    ".jpeg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}


def _image_format(name):
    if hasattr(QImage, name):
        return getattr(QImage, name)
    return getattr(QImage.Format, name)


RGBA8888 = _image_format("Format_RGBA8888")
MOUSE_BUTTON_PRESS = (
    QEvent.Type.MouseButtonPress
    if hasattr(QEvent, "Type")
    else QEvent.MouseButtonPress
)
MOUSE_MOVE = QEvent.Type.MouseMove if hasattr(QEvent, "Type") else QEvent.MouseMove
WINDOW_STATE_CHANGE = (
    QEvent.Type.WindowStateChange
    if hasattr(QEvent, "Type")
    else QEvent.WindowStateChange
)
LEFT_MOUSE_BUTTON = (
    Qt.MouseButton.LeftButton
    if hasattr(Qt, "MouseButton")
    else Qt.LeftButton
)
WINDOW_STAYS_ON_TOP = (
    Qt.WindowType.WindowStaysOnTopHint
    if hasattr(Qt, "WindowType")
    else Qt.WindowStaysOnTopHint
)
WINDOW_MINIMIZE_BUTTON_HINT = (
    Qt.WindowType.WindowMinimizeButtonHint
    if hasattr(Qt, "WindowType")
    else Qt.WindowMinimizeButtonHint
)


def _image_bytes(image):
    pointer = image.constBits()
    size = image.sizeInBytes() if hasattr(image, "sizeInBytes") else image.byteCount()
    if hasattr(pointer, "asstring"):
        return pointer.asstring(size)
    return bytes(pointer[:size])


def _set_image_bytes(image, pixels):
    pointer = image.bits()
    size = image.sizeInBytes() if hasattr(image, "sizeInBytes") else image.byteCount()
    if hasattr(pointer, "setsize"):
        pointer.setsize(size)
    pointer[:size] = pixels


def _canvas_image(image, canvas_width, canvas_height, position):
    canvas = QImage(canvas_width, canvas_height, RGBA8888)
    canvas.fill(0)
    painter = QPainter(canvas)
    try:
        painter.drawImage(position[0], position[1], image)
    finally:
        painter.end()
    return canvas


def _load_image(path):
    image = QImage(path)
    if image.isNull():
        raise ValueError("Krita could not read image: {}".format(path))
    return image


def _discover_pairs(folder):
    files = sorted(
        name
        for name in os.listdir(folder)
        if os.path.isfile(os.path.join(folder, name))
        and os.path.splitext(name)[1].lower() in SUPPORTED_EXTENSIONS
    )
    by_name = {name.lower(): name for name in files}
    pairs = []
    for name in files:
        stem, extension = os.path.splitext(name)
        if stem.lower().endswith("_depth"):
            continue
        depth_name = "{}_depth{}".format(stem, extension)
        actual_depth_name = by_name.get(depth_name.lower())
        if actual_depth_name:
            pairs.append(
                (
                    os.path.join(folder, name),
                    os.path.join(folder, actual_depth_name),
                    stem,
                )
            )
    if not pairs:
        raise ValueError(
            "No matching image pairs were found. Each depth map must have the "
            "same filename as its artwork with '_depth' before the extension."
        )
    pairs.reverse()
    return pairs


def _slicer_records_from_document(document):
    records = []
    names = set()
    required_names = {
        "Remaining Artwork",
        "Depth Map",
    }
    for group in document.rootNode().childNodes():
        children = group.childNodes()
        child_names = [child.name() for child in children]
        if not all(child_names.count(name) == 1 for name in required_names):
            continue
        name = group.name()
        if name in names:
            raise ValueError(
                "The document contains multiple slicer groups named '{}'."
                .format(name)
            )
        names.add(name)
        records.append((None, None, name, None, None, None, None))
    return records


def _legacy_slicer_groups(document):
    legacy_groups = []
    for group in document.rootNode().childNodes():
        children = group.childNodes()
        named = {}
        for child in children:
            named.setdefault(child.name(), []).append(child)
        depth_nodes = named.get("Depth Map", [])
        source_nodes = named.get("Original", []) + named.get(
            "Original Artwork", []
        )
        band_nodes = [
            named[name][0]
            for name in ("Near", "Middle", "Far")
            if len(named.get(name, [])) == 1
        ]
        if (
            len(depth_nodes) == 1
            and len(source_nodes) == 1
            and len(band_nodes) == 3
            and all(
                len(named.get(name, [])) == 1
                for name in ("Near", "Middle", "Far")
            )
            and "Remaining Artwork" not in named
            and all(
                node.type() == "paintlayer"
                for node in (depth_nodes[0], source_nodes[0]) + tuple(band_nodes)
            )
        ):
            legacy_groups.append(
                {
                    "group": group,
                    "source_node": source_nodes[0],
                    "depth_node": depth_nodes[0],
                    "band_nodes": band_nodes,
                }
            )
    return legacy_groups


def _document_paint_layers(document):
    layers = []

    def visit(parent, prefix):
        for node in parent.childNodes():
            path = "{}/{}".format(prefix, node.name()) if prefix else node.name()
            if node.type() == "grouplayer":
                visit(node, path)
            elif node.type() == "paintlayer":
                layers.append((node, path))

    visit(document.rootNode(), "")
    return layers


def _copy_projection_as_rgba_u8(document, source_node, name):
    if source_node.type() != "paintlayer":
        raise ValueError(
            "Layer '{}' is not a paint layer and cannot be prepared for slicing."
            .format(source_node.name())
        )
    duplicate = source_node.duplicate()
    if duplicate is None:
        raise RuntimeError(
            "Krita could not duplicate layer '{}'.".format(source_node.name())
        )
    profiles = Krita.instance().profiles("RGBA", "U8")
    profile = document.colorProfile()
    if profile not in profiles:
        profile = source_node.colorProfile()
    if profile not in profiles:
        if not profiles:
            raise RuntimeError("Krita has no RGBA/U8 color profile available.")
        profile = profiles[0]
    if (
        duplicate.colorModel() != "RGBA"
        or duplicate.colorDepth() != "U8"
        or duplicate.colorProfile() != profile
    ):
        if not duplicate.setColorSpace("RGBA", "U8", profile):
            raise RuntimeError(
                "Krita could not convert '{}' to RGBA/U8.".format(
                    source_node.name()
                )
            )
    width = document.width()
    height = document.height()
    pixels = bytes(duplicate.projectionPixelData(0, 0, width, height))
    if len(pixels) != width * height * 4:
        raise RuntimeError(
            "Krita could not read full-canvas pixels from layer '{}'."
            .format(source_node.name())
        )

    normalized = document.createNode(name, "paintlayer")
    if normalized is None:
        raise RuntimeError("Krita could not create the '{}' layer.".format(name))
    if (
        normalized.colorModel() != "RGBA"
        or normalized.colorDepth() != "U8"
        or normalized.colorProfile() != profile
    ):
        if not normalized.setColorSpace("RGBA", "U8", profile):
            raise RuntimeError("Krita could not create an RGBA/U8 layer.")
    if not normalized.setPixelData(pixels, 0, 0, width, height):
        raise RuntimeError(
            "Krita could not write normalized pixels to '{}'.".format(name)
        )
    return normalized


def _unique_child_name(group, base_name):
    child_names = {child.name() for child in group.childNodes()}
    candidate = base_name
    suffix = 2
    while candidate in child_names:
        candidate = "{} {}".format(base_name, suffix)
        suffix += 1
    return candidate


def _add_slicer_layers(document, group, source_node, depth_node, created):
    remaining = _copy_projection_as_rgba_u8(
        document, source_node, "Remaining Artwork"
    )
    depth_map = _copy_projection_as_rgba_u8(document, depth_node, "Depth Map")
    for node in (depth_map, remaining):
        if not group.addChildNode(node, None):
            raise RuntimeError(
                "Krita could not add slicer layers to '{}'.".format(group.name())
            )
        created.append((group, node))
    remaining.setVisible(True)
    depth_map.setVisible(False)
    source_node.setVisible(False)
    depth_node.setVisible(False)
    group.setVisible(True)


def _prepare_mapped_groups(document, mappings):
    root = document.rootNode()
    created = []
    created_groups = []
    original_visibility = []
    try:
        for target, source_node, depth_node in mappings:
            if source_node == depth_node:
                raise ValueError("Artwork and depth map must be different layers.")
            if not any(node == source_node for node, _visible in original_visibility):
                original_visibility.append((source_node, source_node.visible()))
            if not any(node == depth_node for node, _visible in original_visibility):
                original_visibility.append((depth_node, depth_node.visible()))

            if target == root:
                group_name = _unique_child_name(
                    root, "{} - Depth Slicer".format(source_node.name())
                )
                group = document.createNode(group_name, "grouplayer")
                if group is None or not root.addChildNode(group, None):
                    raise RuntimeError(
                        "Krita could not create a group for '{}'.".format(
                            source_node.name()
                        )
                    )
                created_groups.append(group)
            else:
                group = target
                if not any(
                    node == group for node, _visible in original_visibility
                ):
                    original_visibility.append((group, group.visible()))

            if {child.name() for child in group.childNodes()} & {
                "Remaining Artwork",
                "Depth Map",
            }:
                raise ValueError(
                    "Destination group '{}' already contains slicer layers."
                    .format(group.name())
                )
            _add_slicer_layers(
                document, group, source_node, depth_node, created
            )
    except (RuntimeError, ValueError):
        for parent, node in reversed(created):
            parent.removeChildNode(node)
        for group in reversed(created_groups):
            root.removeChildNode(group)
        for node, visible in original_visibility:
            node.setVisible(visible)
        document.refreshProjection()
        raise
    document.refreshProjection()


def _prepare_legacy_groups(document, legacy_groups):
    created = []
    original_names = []
    original_visibility = []
    try:
        for item in legacy_groups:
            group = item["group"]
            source_node = item["source_node"]
            depth_node = item["depth_node"]
            band_nodes = item["band_nodes"]
            if not any(
                node == group for node, _visible in original_visibility
            ):
                original_visibility.append((group, group.visible()))
            for node in (source_node, depth_node) + tuple(band_nodes):
                if not any(saved == node for saved, _visible in original_visibility):
                    original_visibility.append((node, node.visible()))

            _add_slicer_layers(
                document, group, source_node, depth_node, created
            )
            original_name = depth_node.name()
            original_names.append((depth_node, original_name))
            depth_node.setName(
                _unique_child_name(group, "Depth Map (Original)")
            )
            for band_node in band_nodes:
                band_node.setVisible(False)
    except (RuntimeError, ValueError):
        for parent, node in reversed(created):
            parent.removeChildNode(node)
        for node, name in original_names:
            node.setName(name)
        for node, visible in original_visibility:
            node.setVisible(visible)
        document.refreshProjection()
        raise
    document.refreshProjection()


def _read_layer_manifest(manifest_path):
    with open(manifest_path, "r", encoding="utf-8") as manifest_file:
        manifest = json.load(manifest_file)

    if not isinstance(manifest, dict):
        raise ValueError("The JSON manifest must contain an object.")
    canvas_width = manifest.get("width")
    canvas_height = manifest.get("height")
    layers = manifest.get("layers")
    if (
        not isinstance(canvas_width, int)
        or isinstance(canvas_width, bool)
        or canvas_width <= 0
        or not isinstance(canvas_height, int)
        or isinstance(canvas_height, bool)
        or canvas_height <= 0
    ):
        raise ValueError("The manifest must provide positive integer width and height.")
    if not isinstance(layers, list) or not layers:
        raise ValueError("The manifest must contain a non-empty 'layers' list.")

    manifest_dir = os.path.dirname(os.path.abspath(manifest_path))
    records = []
    for index, layer in enumerate(layers):
        if not isinstance(layer, dict):
            raise ValueError("Manifest layer {} must be an object.".format(index + 1))

        name = layer.get("name")
        filename = layer.get("filename")
        depth_filename = layer.get("depth_filename")
        median = layer.get("depth_median")
        bounds = tuple(layer.get(key) for key in ("left", "top", "right", "bottom"))
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Manifest layer {} has no valid name.".format(index + 1))
        if not isinstance(filename, str) or not isinstance(depth_filename, str):
            raise ValueError(
                "Manifest layer '{}' must provide filename and depth_filename.".format(
                    name
                )
            )
        if (
            not isinstance(median, (int, float))
            or isinstance(median, bool)
            or not math.isfinite(median)
            or median < 0
            or median > 1
        ):
            raise ValueError(
                "Manifest layer '{}' has an invalid depth_median.".format(name)
            )
        if any(not isinstance(value, int) or isinstance(value, bool) for value in bounds):
            raise ValueError("Manifest layer '{}' has invalid bounds.".format(name))

        left, top, right, bottom = bounds
        if (
            left < 0
            or top < 0
            or right <= left
            or bottom <= top
            or right > canvas_width
            or bottom > canvas_height
        ):
            raise ValueError("Manifest layer '{}' has out-of-range bounds.".format(name))

        source_path = _resolve_manifest_image(manifest_dir, filename, name)
        depth_path = _resolve_manifest_image(
            manifest_dir, depth_filename, "{} depth map".format(name)
        )

        records.append(
            (
                source_path,
                depth_path,
                name,
                None,
                None,
                median,
                (left, top, right, bottom),
            )
        )

    records.reverse()
    return canvas_width, canvas_height, records


def _resolve_manifest_image(manifest_dir, filename, layer_name):
    image_path = os.path.abspath(os.path.join(manifest_dir, filename))
    if os.path.isfile(image_path):
        return image_path

    adjacent_path = os.path.join(manifest_dir, os.path.basename(filename))
    if os.path.isfile(adjacent_path):
        return adjacent_path

    raise ValueError(
        "Image referenced by '{}' was not found:\n{}".format(layer_name, image_path)
    )


def _document_path(document):
    if document is None:
        return ""
    filename = document.fileName()
    if not filename:
        return ""
    return os.path.normcase(os.path.abspath(filename))


def _same_document_file(first, second):
    first_path = _document_path(first)
    second_path = _document_path(second)
    return bool(first_path and second_path and first_path == second_path)


def _activate_document(document):
    instance = Krita.instance()
    window = instance.activeWindow()
    if window is None:
        raise RuntimeError("Krita has no active window to display the KRA document.")

    document_path = _document_path(document)
    view = next(
        (
            candidate
            for candidate in window.views()
            if _document_path(candidate.document()) == document_path
        ),
        None,
    )
    if view is None:
        view = window.addView(document)
    if view is None:
        raise RuntimeError("Krita could not create a view for the KRA document.")

    window.showView(view)
    instance.setActiveDocument(document)


def _center_position(image, canvas_width, canvas_height):
    return (
        (canvas_width - image.width()) // 2,
        (canvas_height - image.height()) // 2,
    )


def _manifest_position(image, canvas_width, canvas_height, bounds, layer_name):
    left, top, right, bottom = bounds
    bounds_width = right - left
    bounds_height = bottom - top
    if image.width() == bounds_width and image.height() == bounds_height:
        return left, top
    if image.width() == canvas_width and image.height() == canvas_height:
        return 0, 0
    raise ValueError(
        "Image dimensions for '{}' do not match its bounds or the manifest canvas."
        .format(layer_name)
    )


def _make_cutouts(
    source,
    depth,
    canvas_width,
    canvas_height,
    midpoint,
    band_width,
    source_position=None,
    depth_position=None,
):
    source_rgba = source.convertToFormat(RGBA8888)
    depth_rgba = depth.convertToFormat(RGBA8888)
    source_data = _image_bytes(source_rgba)
    depth_data = _image_bytes(depth_rgba)
    source_stride = source_rgba.bytesPerLine()
    depth_stride = depth_rgba.bytesPerLine()
    source_x, source_y = source_position or _center_position(
        source, canvas_width, canvas_height
    )
    depth_x, depth_y = depth_position or _center_position(
        depth, canvas_width, canvas_height
    )
    near_limit = midpoint - band_width // 2
    far_limit = near_limit + band_width

    near = bytearray(source.width() * source.height() * 4)
    middle = bytearray(source.width() * source.height() * 4)
    far = bytearray(source.width() * source.height() * 4)
    bands = (near, middle, far)

    for y in range(source.height()):
        canvas_y = source_y + y
        depth_row = canvas_y - depth_y
        for x in range(source.width()):
            source_index = y * source_stride + x * 4
            red, green, blue, alpha = source_data[source_index : source_index + 4]
            if alpha == 0:
                continue

            depth_col = source_x + x - depth_x
            if (
                depth_row < 0
                or depth_row >= depth.height()
                or depth_col < 0
                or depth_col >= depth.width()
            ):
                continue

            depth_index = depth_row * depth_stride + depth_col * 4
            gray = depth_data[depth_index]
            depth_alpha = depth_data[depth_index + 3]
            output_alpha = (alpha * depth_alpha + 127) // 255
            if output_alpha == 0:
                continue

            if gray < near_limit:
                target = near
            elif gray <= far_limit:
                target = middle
            else:
                target = far

            output_index = (y * source.width() + x) * 4
            target[output_index : output_index + 4] = bytes(
                (red, green, blue, output_alpha)
            )

    images = []
    for pixels in bands:
        image = QImage(source.width(), source.height(), RGBA8888)
        _set_image_bytes(image, pixels)
        images.append(image)
    return images


def _gray_levels_lookup(black_point, white_point, quantization_levels):
    if not 0 <= black_point < white_point <= 255:
        raise ValueError("The white point must be greater than the black point.")
    if not 2 <= quantization_levels <= 256:
        raise ValueError("Quantization levels must be between 2 and 256.")

    input_range = white_point - black_point
    lookup = bytearray(256)
    for gray in range(256):
        if gray <= black_point:
            adjusted = 0
        elif gray >= white_point:
            adjusted = 255
        else:
            adjusted = (
                (gray - black_point) * 255 + input_range // 2
            ) // input_range

        bucket = (adjusted * (quantization_levels - 1) + 127) // 255
        lookup[gray] = (
            bucket * 255 + (quantization_levels - 1) // 2
        ) // (quantization_levels - 1)
    return bytes(lookup)


def _selection_mask_bytes(
    source_data,
    source_stride,
    depth_data,
    depth_stride,
    width,
    height,
    center,
    tolerance,
    black_point=0,
    white_point=255,
    quantization_levels=256,
):
    gray_lookup = _gray_levels_lookup(
        black_point, white_point, quantization_levels
    )
    center = gray_lookup[center]
    lower = max(0, center - tolerance)
    upper = min(255, center + tolerance)
    mask = bytearray(width * height)
    selected_count = 0
    for y in range(height):
        source_row = y * source_stride
        depth_row = y * depth_stride
        for x in range(width):
            source_index = source_row + x * 4
            depth_index = depth_row + x * 4
            if source_data[source_index + 3] == 0 or depth_data[depth_index + 3] == 0:
                continue
            gray = gray_lookup[depth_data[depth_index]]
            if lower <= gray <= upper:
                mask[y * width + x] = 255
                selected_count += 1
    return mask, selected_count


def _extract_masked_pixels(source_data, mask):
    if len(source_data) != len(mask) * 4:
        raise ValueError("The artwork pixel data is not RGBA8.")

    extracted = bytearray(len(source_data))
    remaining = bytearray(source_data)
    extracted_count = 0
    for pixel_index, coverage in enumerate(mask):
        source_index = pixel_index * 4
        alpha = source_data[source_index + 3]
        if coverage == 0 or alpha == 0:
            continue

        extracted_alpha = (alpha * coverage + 127) // 255
        if extracted_alpha == 0:
            continue

        remaining_alpha = 0
        if extracted_alpha < 255:
            remaining_alpha = (
                (alpha - extracted_alpha) * 255
                + (255 - extracted_alpha) // 2
            ) // (255 - extracted_alpha)

        extracted[source_index : source_index + 3] = source_data[
            source_index : source_index + 3
        ]
        extracted[source_index + 3] = extracted_alpha
        if remaining_alpha == 0:
            remaining[source_index : source_index + 4] = b"\x00\x00\x00\x00"
        else:
            remaining[source_index + 3] = remaining_alpha
        if extracted_alpha:
            extracted_count += 1
    return bytes(extracted), bytes(remaining), extracted_count


def _save_png(image, path):
    if not image.save(path, "PNG"):
        raise OSError("Could not write PNG: {}".format(path))


def _build_ora(
    pairs,
    canvas_width,
    canvas_height,
    midpoint,
    band_width,
    path,
    interactive_slicing=False,
):
    image_root = ET.Element(
        "image",
        {
            "version": "0.0.1",
            "w": str(canvas_width),
            "h": str(canvas_height),
            "name": "Paired depth artwork",
        },
    )
    root_stack = ET.SubElement(image_root, "stack")
    merged = QImage(canvas_width, canvas_height, RGBA8888)
    merged.fill(0)
    painter = QPainter(merged)
    assets = []
    asset_index = 0

    try:
        for record in pairs:
            source_path, depth_path, group_name = record[:3]
            source_position = record[3] if len(record) > 3 else None
            depth_position = record[4] if len(record) > 4 else None
            bounds = record[6] if len(record) > 6 else None
            source = _load_image(source_path)
            depth = _load_image(depth_path)
            if bounds is not None:
                source_position = _manifest_position(
                    source,
                    canvas_width,
                    canvas_height,
                    bounds,
                    group_name,
                )
                depth_position = _manifest_position(
                    depth,
                    canvas_width,
                    canvas_height,
                    bounds,
                    "{} depth map".format(group_name),
                )
            elif source_position is None:
                source_position = _center_position(source, canvas_width, canvas_height)
                depth_position = _center_position(depth, canvas_width, canvas_height)
            source_x, source_y = source_position
            depth_x, depth_y = depth_position
            painter.drawImage(source_x, source_y, source)

            group = ET.SubElement(
                root_stack,
                "stack",
                {
                    "name": group_name,
                    "opacity": "1.0",
                    "visibility": "visible",
                    "composite-op": "svg:src-over",
                },
            )

            if interactive_slicing:
                source_canvas = _canvas_image(
                    source, canvas_width, canvas_height, source_position
                )
                depth_canvas = _canvas_image(
                    depth, canvas_width, canvas_height, depth_position
                )
                layers = (
                    (depth_canvas, "Depth Map", 0, 0, "hidden"),
                    (source_canvas, "Remaining Artwork", 0, 0, "visible"),
                    (source_canvas, "Original Artwork (Backup)", 0, 0, "hidden"),
                )
            else:
                cutouts = _make_cutouts(
                    source,
                    depth,
                    canvas_width,
                    canvas_height,
                    midpoint,
                    band_width,
                    source_position,
                    depth_position,
                )
                layers = (
                    (depth, "Depth Map", depth_x, depth_y, "hidden"),
                    (cutouts[0], "Near", source_x, source_y, "visible"),
                    (cutouts[1], "Middle", source_x, source_y, "visible"),
                    (cutouts[2], "Far", source_x, source_y, "visible"),
                    (source, "Original", source_x, source_y, "hidden"),
                )

            for layer_image, layer_name, x, y, visibility in layers:
                asset_index += 1
                asset_name = "layer_{}.png".format(asset_index)
                asset_path = os.path.join(os.path.dirname(path), asset_name)
                _save_png(layer_image, asset_path)
                assets.append((asset_name, asset_path))
                ET.SubElement(
                    group,
                    "layer",
                    {
                        "name": layer_name,
                        "src": "data/{}".format(asset_name),
                        "x": str(x),
                        "y": str(y),
                        "opacity": "1.0",
                        "visibility": visibility,
                        "composite-op": "svg:src-over",
                    },
                )
    finally:
        painter.end()

    merged_path = os.path.join(os.path.dirname(path), "mergedimage.png")
    thumbnail_path = os.path.join(os.path.dirname(path), "thumbnail.png")
    _save_png(merged, merged_path)
    thumb_scale = min(256.0 / canvas_width, 256.0 / canvas_height)
    thumbnail = merged.scaled(
        max(1, int(canvas_width * thumb_scale)),
        max(1, int(canvas_height * thumb_scale)),
    )
    _save_png(thumbnail, thumbnail_path)

    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "mimetype",
            "image/openraster",
            compress_type=zipfile.ZIP_STORED,
        )
        archive.writestr(
            "stack.xml",
            ET.tostring(image_root, encoding="utf-8", xml_declaration=True),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        archive.write(merged_path, "mergedimage.png")
        archive.write(thumbnail_path, "Thumbnails/thumbnail.png")
        for asset_name, asset_path in assets:
            archive.write(asset_path, "data/{}".format(asset_name))


class DepthSettingsDialog(QDialog):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Paired image build options")
        layout = QVBoxLayout(self)
        self.interactive_slicing = QCheckBox(
            "Open the interactive Depth Range Slicer"
        )
        self.interactive_slicing.setChecked(True)
        self.interactive_slicing.toggled.connect(self._set_band_controls_enabled)
        layout.addWidget(self.interactive_slicing)
        layout.addWidget(
            QLabel(
                "Interactive mode is recommended for paired images without a "
                "JSON manifest. Uncheck it to create fixed Near/Middle/Far layers."
            )
        )

        form = QFormLayout()
        self.midpoint = QSpinBox()
        self.midpoint.setRange(0, 255)
        self.midpoint.setValue(128)
        self.band_width = QSpinBox()
        self.band_width.setRange(0, 255)
        self.band_width.setValue(48)
        form.addRow("Middle gray value:", self.midpoint)
        form.addRow("Middle band width:", self.band_width)
        layout.addLayout(form)
        self._set_band_controls_enabled(self.interactive_slicing.isChecked())

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
            if hasattr(QDialogButtonBox, "StandardButton")
            else QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _set_band_controls_enabled(self, interactive):
        self.midpoint.setEnabled(not interactive)
        self.band_width.setEnabled(not interactive)


class ColdStartSetupDialog(QDialog):
    def __init__(self, document):
        super().__init__(QApplication.activeWindow())
        self.setWindowTitle("Prepare document for depth slicing")
        self._document_root = document.rootNode()
        self._layers = _document_paint_layers(document)
        self._rows = []

        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                "Map each artwork paint layer to its depth map. A new top-level "
                "group will be created automatically for every pair. Preparation "
                "adds normalized copies, hides the selected inputs, and preserves "
                "their original pixels. You can undo the changes in Krita."
            )
        )
        self._rows_layout = QVBoxLayout()
        layout.addLayout(self._rows_layout)
        add_row_button = QPushButton("Add another artwork/depth pair")
        add_row_button.clicked.connect(self._add_row)
        layout.addWidget(add_row_button)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
            if hasattr(QDialogButtonBox, "StandardButton")
            else QDialogButtonBox.Ok | QDialogButtonBox.Cancel
        )
        buttons.button(
            QDialogButtonBox.StandardButton.Ok
            if hasattr(QDialogButtonBox, "StandardButton")
            else QDialogButtonBox.Ok
        ).setText("Prepare and Open Slicer")
        buttons.accepted.connect(self._accept_mappings)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._add_row()

    def _add_row(self):
        row_widget = QWidget(self)
        row_layout = QHBoxLayout(row_widget)
        row_layout.setContentsMargins(0, 0, 0, 0)
        source_combo = QComboBox(row_widget)
        depth_combo = QComboBox(row_widget)
        source_combo.addItem("Select artwork layer", None)
        depth_combo.addItem("Select depth-map layer", None)
        row_layout.addWidget(source_combo)
        row_layout.addWidget(depth_combo)
        source_combo.currentIndexChanged.connect(self._refresh_layer_choices)
        depth_combo.currentIndexChanged.connect(self._refresh_layer_choices)
        remove_button = QPushButton("Remove")
        remove_button.clicked.connect(
            lambda _checked=False, widget=row_widget: self._remove_row(widget)
        )
        row_layout.addWidget(remove_button)
        self._rows_layout.addWidget(row_widget)
        self._rows.append(
            {
                "widget": row_widget,
                "source": source_combo,
                "depth": depth_combo,
            }
        )
        self._refresh_layer_choices()

    def _refresh_layer_choices(self, _index=None):
        selected = [
            {
                role: row[role].itemData(row[role].currentIndex())
                for role in ("source", "depth")
            }
            for row in self._rows
        ]
        placeholders = {
            "source": "Select artwork layer",
            "depth": "Select depth-map layer",
        }
        for row_index, row in enumerate(self._rows):
            for role in ("source", "depth"):
                combo = row[role]
                current = selected[row_index][role]
                unavailable = [
                    selected[other_index][other_role]
                    for other_index in range(len(self._rows))
                    for other_role in ("source", "depth")
                    if (other_index != row_index or other_role != role)
                    and selected[other_index][other_role] is not None
                ]
                was_blocked = combo.blockSignals(True)
                combo.clear()
                combo.addItem(placeholders[role], None)
                for node, label in self._layers:
                    if node == current or not any(
                        node == used_node for used_node in unavailable
                    ):
                        combo.addItem(label, node)
                if current is not None:
                    current_index = next(
                        (
                            index
                            for index in range(combo.count())
                            if combo.itemData(index) == current
                        ),
                        -1,
                    )
                    if current_index >= 0:
                        combo.setCurrentIndex(current_index)
                combo.blockSignals(was_blocked)

    def _remove_row(self, row_widget):
        if len(self._rows) <= 1:
            return
        row = next(item for item in self._rows if item["widget"] is row_widget)
        self._rows.remove(row)
        self._rows_layout.removeWidget(row_widget)
        row_widget.deleteLater()
        self._refresh_layer_choices()

    def mappings(self):
        result = []
        inputs = []
        for row in self._rows:
            source = row["source"].itemData(row["source"].currentIndex())
            depth = row["depth"].itemData(row["depth"].currentIndex())
            if source is None or depth is None:
                raise ValueError(
                    "Choose an artwork layer and a depth-map layer for every row."
                )
            if source == depth:
                raise ValueError(
                    "An artwork layer and its depth map must be different layers."
                )
            if any(source == previous or depth == previous for previous in inputs):
                raise ValueError(
                    "A paint layer cannot be used in more than one mapping."
                )
            inputs.extend((source, depth))
            result.append((self._document_root, source, depth))
        return result

    def _accept_mappings(self):
        try:
            self.mappings()
        except ValueError as error:
            QMessageBox.warning(self, "Depth Range Slicer", str(error))
            return
        self.accept()


class DepthSlicerDialog(QDialog):
    def __init__(self, document, records, parent=None):
        super().__init__(parent)
        self.document = document
        self._entries = []
        self._application = QApplication.instance()
        self._sampling_armed = False
        self._range_preview_active = False
        self._folded = False
        self._saved_geometry = None
        self._sampling_view = None
        self._canvas_widget = None
        self._canvas_widget_is_root = False
        self._canvas_position = None
        root_groups = document.rootNode().childNodes()

        for record in records:
            source_path, depth_path, name = record[:3]
            bounds = record[6] if len(record) > 6 else None
            group = next(
                (node for node in root_groups if node.name() == name),
                None,
            )
            if group is None:
                raise RuntimeError("Could not find imported layer group '{}'.".format(name))

            children = group.childNodes()
            source_node = next(
                (node for node in children if node.name() == "Remaining Artwork"),
                None,
            )
            depth_node = next(
                (node for node in children if node.name() == "Depth Map"),
                None,
            )
            backup_node = next(
                (node for node in children if node.name() == "Original Artwork (Backup)"),
                None,
            )
            if source_node is None or depth_node is None:
                raise RuntimeError(
                    "Imported group '{}' is missing an expected artwork/depth layer."
                    .format(name)
                )

            self._entries.append(
                {
                    "name": name,
                    "group": group,
                    "source_node": source_node,
                    "depth_node": depth_node,
                    "backup_node": backup_node,
                    "source_path": source_path,
                    "depth_path": depth_path,
                    "bounds": bounds,
                    "slice_count": 0,
                    "images": None,
                }
            )

        if not self._entries:
            raise RuntimeError("There are no manifest groups to slice.")

        self.setWindowTitle("Depth Range Slicer")
        self.setModal(False)
        self.setWindowFlags(
            self.windowFlags()
            | WINDOW_STAYS_ON_TOP
            | WINDOW_MINIMIZE_BUTTON_HINT
        )
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        self._panel_stack = QStackedWidget(self)
        self._normal_panel = QWidget(self._panel_stack)
        self._compact_panel = QWidget(self._panel_stack)
        self._panel_stack.addWidget(self._normal_panel)
        self._panel_stack.addWidget(self._compact_panel)
        root_layout.addWidget(self._panel_stack)

        compact_layout = QHBoxLayout(self._compact_panel)
        compact_layout.setContentsMargins(6, 2, 6, 2)
        compact_layout.setSpacing(6)
        compact_layout.addWidget(QLabel("Depth Slicer"))
        compact_layout.addStretch()
        restore_button = QPushButton("Restore")
        restore_button.clicked.connect(self._restore_from_corner)
        compact_layout.addWidget(restore_button)

        layout = QVBoxLayout(self._normal_panel)
        layout.addWidget(
            QLabel(
                "Choose a group and gray range, preview it as a canvas selection, "
                "refine it with Krita's polygonal or freehand selection tools, "
                "then extract the edited area."
            )
        )

        navigation = QHBoxLayout()
        previous_button = QPushButton("Previous group")
        previous_button.clicked.connect(
            lambda: self._change_group(-1)
        )
        navigation.addWidget(previous_button)
        form = QFormLayout()
        self.group_selector = QComboBox()
        for entry in self._entries:
            self.group_selector.addItem(entry["name"])
        form.addRow("Active group:", self.group_selector)
        navigation.addLayout(form)
        next_button = QPushButton("Next group")
        next_button.clicked.connect(lambda: self._change_group(1))
        navigation.addWidget(next_button)
        layout.addLayout(navigation)

        self.center_value = QSpinBox()
        self.center_value.setRange(0, 255)
        self.center_value.setValue(128)
        form.addRow("Raw center gray:", self.center_value)

        self.tolerance_slider = QSlider(
            Qt.Orientation.Horizontal
            if hasattr(Qt, "Orientation")
            else Qt.Horizontal
        )
        self.tolerance_slider.setRange(0, 127)
        self.tolerance_slider.setValue(8)
        form.addRow("Range +/-:", self.tolerance_slider)
        self.level_black_point = QSlider(
            Qt.Orientation.Horizontal
            if hasattr(Qt, "Orientation")
            else Qt.Horizontal
        )
        self.level_black_point.setRange(0, 254)
        self.level_black_point.setValue(0)
        self.level_black_value = QLabel("0")
        black_point_row = QHBoxLayout()
        black_point_row.addWidget(self.level_black_point)
        black_point_row.addWidget(self.level_black_value)
        form.addRow("Levels black point:", black_point_row)

        self.level_white_point = QSlider(
            Qt.Orientation.Horizontal
            if hasattr(Qt, "Orientation")
            else Qt.Horizontal
        )
        self.level_white_point.setRange(1, 255)
        self.level_white_point.setValue(255)
        self.level_white_value = QLabel("255")
        white_point_row = QHBoxLayout()
        white_point_row.addWidget(self.level_white_point)
        white_point_row.addWidget(self.level_white_value)
        form.addRow("Levels white point:", white_point_row)
        self.level_black_point.valueChanged.connect(
            lambda value: self.level_black_value.setText(str(value))
        )
        self.level_white_point.valueChanged.connect(
            lambda value: self.level_white_value.setText(str(value))
        )
        self.level_black_point.valueChanged.connect(
            self._keep_white_point_above
        )
        self.level_white_point.valueChanged.connect(
            self._keep_black_point_below
        )

        self.quantization_levels = QSlider(
            Qt.Orientation.Horizontal
            if hasattr(Qt, "Orientation")
            else Qt.Horizontal
        )
        self.quantization_levels.setRange(2, 256)
        self.quantization_levels.setValue(256)
        self.quantization_value = QLabel("256")
        quantization_row = QHBoxLayout()
        quantization_row.addWidget(self.quantization_levels)
        quantization_row.addWidget(self.quantization_value)
        form.addRow("Quantization levels (256 = off):", quantization_row)
        self.quantization_levels.valueChanged.connect(
            lambda value: self.quantization_value.setText(str(value))
        )
        self._levels_preview_timer = QTimer(self)
        self._levels_preview_timer.setSingleShot(True)
        self._levels_preview_timer.setInterval(180)
        self._levels_preview_timer.timeout.connect(self._refresh_levels_preview)
        self.level_black_point.valueChanged.connect(
            self._schedule_levels_preview
        )
        self.level_white_point.valueChanged.connect(
            self._schedule_levels_preview
        )
        self.quantization_levels.valueChanged.connect(
            self._schedule_levels_preview
        )

        self.tolerance_label = QLabel(
            "Tolerance: +/- 8 processed gray levels"
        )
        self.tolerance_slider.valueChanged.connect(
            lambda value: self.tolerance_label.setText(
                "Tolerance: +/- {} processed gray levels".format(value)
            )
        )
        layout.addLayout(form)
        layout.addWidget(self.tolerance_label)
        layout.addWidget(
            QLabel(
                "Shared Levels affect selection matching only; saved depth maps "
                "are unchanged. Changes refresh the current preview and replace "
                "manual selection edits."
            )
        )

        self.status = QLabel("Preparing depth map for canvas sampling.")
        layout.addWidget(self.status)

        self.pipette_button = QPushButton("Pick gray from canvas")
        self.pipette_button.clicked.connect(self._toggle_pipette)
        layout.addWidget(self.pipette_button)

        prepare_button = QPushButton("Show active depth map for picking")
        prepare_button.clicked.connect(self._prepare_active_group)
        layout.addWidget(prepare_button)

        select_button = QPushButton("Select matching pixels")
        select_button.clicked.connect(lambda: self._select_range())
        layout.addWidget(select_button)

        extract_button = QPushButton("Extract selected depth range")
        extract_button.clicked.connect(self._extract_range)
        extract_button.setMinimumHeight(42)
        extract_button.setStyleSheet(
            "QPushButton { background-color: #2e7d32; color: white; "
            "font-weight: bold; padding: 7px; }"
            "QPushButton:hover { background-color: #388e3c; }"
        )
        layout.addWidget(extract_button)

        self.collapse_button = QPushButton("Collapse all groups")
        self.collapse_button.clicked.connect(self._toggle_group_collapse)
        layout.addWidget(self.collapse_button)

        self.visibility_button = QPushButton("Hide all layers")
        self.visibility_button.clicked.connect(self._toggle_all_visibility)
        layout.addWidget(self.visibility_button)

        only_group_button = QPushButton("Show only current group")
        only_group_button.clicked.connect(self._show_current_group_only)
        layout.addWidget(only_group_button)

        show_art_button = QPushButton("Show composed artwork")
        show_art_button.clicked.connect(self._restore_all_groups)
        layout.addWidget(show_art_button)

        self.group_selector.currentIndexChanged.connect(
            self._prepare_active_group
        )
        self._capture_visibility()
        self._prepare_active_group()
        self._update_global_button_labels()

    def _change_group(self, offset):
        index = max(
            0,
            min(
                self.group_selector.count() - 1,
                self.group_selector.currentIndex() + offset,
            ),
        )
        if index != self.group_selector.currentIndex():
            self.group_selector.setCurrentIndex(index)

    def closeEvent(self, event):
        self._levels_preview_timer.stop()
        self._set_sampling_armed(False)
        super().closeEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == WINDOW_STATE_CHANGE and self.isMinimized():
            QTimer.singleShot(0, self._fold_to_corner)

    def _fold_to_corner(self):
        if not self._folded:
            normal_geometry = self.normalGeometry()
            self._saved_geometry = (
                normal_geometry
                if not normal_geometry.isNull()
                else self.geometry()
            )
        self._folded = True
        self._panel_stack.removeWidget(self._normal_panel)
        self._panel_stack.setCurrentWidget(self._compact_panel)
        self.showNormal()
        self.resize(200, 42)

        screen_getter = getattr(self, "screen", None)
        screen = screen_getter() if callable(screen_getter) else None
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is not None:
            available_geometry = screen.availableGeometry()
            frame_geometry = self.frameGeometry()
            self.move(
                available_geometry.left() + 10,
                available_geometry.bottom() - frame_geometry.height() - 10,
            )
        self.raise_()

    def _restore_from_corner(self):
        if not self._folded:
            return
        self._folded = False
        if self._panel_stack.indexOf(self._normal_panel) < 0:
            self._panel_stack.addWidget(self._normal_panel)
        self._panel_stack.setCurrentWidget(self._normal_panel)
        self.showNormal()
        if self._saved_geometry is not None:
            self.setGeometry(self._saved_geometry)
        self._saved_geometry = None
        self.raise_()
        self.activateWindow()

    def _keep_white_point_above(self, black_point):
        self.level_white_point.setMinimum(black_point + 1)

    def _keep_black_point_below(self, white_point):
        self.level_black_point.setMaximum(white_point - 1)

    def _schedule_levels_preview(self, _value=None):
        if self._range_preview_active:
            self._levels_preview_timer.start()

    def _refresh_levels_preview(self):
        if self._range_preview_active:
            self._select_range()

    def _active_entry(self):
        return self._entries[self.group_selector.currentIndex()]

    def _bind_document(self, document):
        root_groups = document.rootNode().childNodes()
        for entry in self._entries:
            group = next(
                (node for node in root_groups if node.name() == entry["name"]),
                None,
            )
            if group is None:
                raise RuntimeError(
                    "Could not find group '{}' in the active KRA document.".format(
                        entry["name"]
                    )
                )
            children = group.childNodes()
            source_node = next(
                (node for node in children if node.name() == "Remaining Artwork"),
                None,
            )
            depth_node = next(
                (node for node in children if node.name() == "Depth Map"),
                None,
            )
            backup_node = next(
                (node for node in children if node.name() == "Original Artwork (Backup)"),
                None,
            )
            if source_node is None or depth_node is None:
                raise RuntimeError(
                    "Group '{}' is missing an expected artwork/depth layer.".format(
                        entry["name"]
                    )
                )

            entry["group"] = group
            entry["source_node"] = source_node
            entry["depth_node"] = depth_node
            entry["backup_node"] = backup_node
            entry["slice_count"] = max(
                entry["slice_count"],
                sum(
                    1
                    for child in children
                    if child.name().startswith("Depth ")
                    and child.name() != "Depth Map"
                ),
            )
        self.document = document

    def _ensure_active_document(self):
        active_document = Krita.instance().activeDocument()
        if _same_document_file(active_document, self.document):
            self._bind_document(active_document)
        else:
            _activate_document(self.document)
        window = Krita.instance().activeWindow()
        view = window.activeView() if window is not None else None
        if view is None or not _same_document_file(view.document(), self.document):
            raise RuntimeError("Could not activate the KRA canvas view.")
        self._sampling_view = view

    def _load_active_images(self, entry):
        if entry["images"] is None:
            canvas_width = self.document.width()
            canvas_height = self.document.height()
            pixels_by_node = []
            for node, label in (
                (entry["source_node"], "Remaining Artwork"),
                (entry["depth_node"], "Depth Map"),
            ):
                if node.colorModel() != "RGBA" or node.colorDepth() != "U8":
                    raise RuntimeError(
                        "{} in group '{}' must be RGBA/U8.".format(
                            label, entry["name"]
                        )
                    )
                pixels_by_node.append(
                    bytes(
                        node.pixelData(
                            0, 0, canvas_width, canvas_height
                        )
                    )
                )
            source_data, depth_data = pixels_by_node
            expected_size = canvas_width * canvas_height * 4
            if len(source_data) != expected_size or len(depth_data) != expected_size:
                raise RuntimeError(
                    "Krita could not read full-canvas RGBA/U8 data from group "
                    "'{}'.".format(entry["name"])
                )
            images = []
            for pixels in (source_data, depth_data):
                image = QImage(canvas_width, canvas_height, RGBA8888)
                _set_image_bytes(image, pixels)
                images.append(image)
            entry["images"] = tuple(images)
        return entry["images"]

    def _clear_selection(self):
        self._levels_preview_timer.stop()
        self._range_preview_active = False
        selection = self.document.selection()
        if selection is not None:
            selection.clear()

    def _remaining_artwork_data(self, entry):
        source_node = entry["source_node"]
        if (
            source_node.colorModel() != "RGBA"
            or source_node.colorDepth() != "U8"
        ):
            raise RuntimeError(
                "Depth extraction requires an RGBA/U8 Remaining Artwork layer; "
                "this layer is {}/{}.".format(
                    source_node.colorModel(), source_node.colorDepth()
                )
            )

        width = self.document.width()
        height = self.document.height()
        source_data = bytes(source_node.pixelData(0, 0, width, height))
        if len(source_data) != width * height * 4:
            raise RuntimeError(
                "Krita returned incomplete RGBA pixel data for Remaining Artwork."
            )
        return source_data

    def _selection_data(self, entry):
        source_data = self._remaining_artwork_data(entry)
        width = self.document.width()
        height = self.document.height()
        depth_image = self._load_active_images(entry)[1]
        depth_rgba = depth_image.convertToFormat(RGBA8888)
        mask, selected_count = _selection_mask_bytes(
            source_data,
            width * 4,
            _image_bytes(depth_rgba),
            depth_rgba.bytesPerLine(),
            width,
            height,
            self.center_value.value(),
            self.tolerance_slider.value(),
            self.level_black_point.value(),
            self.level_white_point.value(),
            self.quantization_levels.value(),
        )
        return source_data, mask, selected_count

    def _set_selection(self, mask):
        selection = self.document.selection()
        attach_selection = selection is None
        if selection is None:
            selection = Selection()
        else:
            selection.clear()
        selection.setPixelData(
            bytes(mask),
            0,
            0,
            self.document.width(),
            self.document.height(),
        )
        if attach_selection:
            self.document.setSelection(selection)
        self.document.setActiveNode(self._active_entry()["depth_node"])
        self.document.refreshProjection()
        invert_selection_action = Krita.instance().action("invert_selection")
        if invert_selection_action is None:
            raise RuntimeError("Krita's invert-selection action is unavailable.")
        # Two inversions restore antialiased selection values while notifying Krita to redraw.
        invert_selection_action.trigger()
        invert_selection_action.trigger()
        display_selection_action = Krita.instance().action(
            "toggle_display_selection"
        )
        if display_selection_action is None:
            raise RuntimeError("Krita's selection visibility action is unavailable.")
        if not display_selection_action.isChecked():
            display_selection_action.trigger()

    def _select_range(self, sampled_gray=None):
        self._set_sampling_armed(False)
        try:
            self._ensure_active_document()
            _, mask, selected_count = self._selection_data(self._active_entry())
        except (OSError, RuntimeError, ValueError) as error:
            QMessageBox.warning(self, "Depth Range Slicer", str(error))
            return
        if selected_count == 0:
            had_preview = self._range_preview_active
            if had_preview and self.document.selection() is not None:
                try:
                    self._set_selection(mask)
                except RuntimeError as error:
                    self._range_preview_active = False
                    QMessageBox.warning(self, "Depth Range Slicer", str(error))
                    return
            else:
                self._clear_selection()
            self._range_preview_active = True
            self.status.setText(
                "No unextracted artwork pixels match this gray range."
            )
            return
        try:
            self._set_selection(mask)
        except RuntimeError as error:
            self._range_preview_active = False
            QMessageBox.warning(self, "Depth Range Slicer", str(error))
            return
        self._range_preview_active = True
        processed_center = _gray_levels_lookup(
            self.level_black_point.value(),
            self.level_white_point.value(),
            self.quantization_levels.value(),
        )[self.center_value.value()]
        prefix = (
            "Pipette picked raw gray {} (processed to {}). ".format(
                sampled_gray, processed_center
            )
            if sampled_gray is not None
            else ""
        )
        self.status.setText(
            "{}Selected {} remaining artwork pixels for processed gray {} +/- {}. "
            "Refine the canvas selection with polygonal/freehand tools, then "
            "extract it.".format(
                prefix,
                selected_count,
                processed_center,
                self.tolerance_slider.value(),
            )
        )

    def _prepare_active_group(self, _index=None):
        entry = self._active_entry()
        try:
            self._ensure_active_document()
        except RuntimeError as error:
            self.status.setText(str(error))
            return
        self._set_sampling_armed(False)
        self._clear_selection()
        for root_node in self.document.rootNode().childNodes():
            root_node.setVisible(root_node == entry["group"])
        for other in self._entries:
            other["group"].setVisible(other is entry)
            for child in other["group"].childNodes():
                child.setVisible(other is entry and child == entry["depth_node"])
        self.document.setActiveNode(entry["depth_node"])
        self.document.refreshProjection()
        self._update_global_button_labels()
        self.status.setText(
            "Only '{}' depth map is visible. Use Pick gray from canvas, then "
            "click an opaque pixel.".format(entry["name"])
        )

    def _toggle_pipette(self):
        if self._sampling_armed:
            self._set_sampling_armed(False)
            self.status.setText("Pipette canceled.")
            return
        try:
            self._ensure_active_document()
        except RuntimeError as error:
            QMessageBox.warning(self, "Depth Range Slicer", str(error))
            return
        self._prepare_active_group()
        self._canvas_position = None
        self._set_sampling_armed(True)
        self.status.setText(
            "Pipette active: click an opaque pixel on the visible depth map."
        )

    def _set_sampling_armed(self, armed):
        if self._application is None:
            return
        if armed and not self._sampling_armed:
            self._application.installEventFilter(self)
        elif not armed and self._sampling_armed:
            self._application.removeEventFilter(self)
        self._sampling_armed = armed
        self.pipette_button.setText(
            "Cancel pipette" if armed else "Pick gray from canvas"
        )

    def _record_canvas_position(self, watched):
        widget = watched
        canvas_widget = None
        while widget is not None:
            class_name = widget.metaObject().className().lower()
            object_name = widget.objectName().lower()
            if "canvas" in class_name or "canvas" in object_name:
                canvas_widget = widget
                break
            widget = widget.parent()
        if canvas_widget is None or self._sampling_view is None:
            return False

        self._canvas_widget = canvas_widget
        self._canvas_widget_is_root = True
        self._canvas_position = None
        flake_to_canvas = getattr(
            self._sampling_view, "flakeToCanvasTransform", None
        )
        flake_to_image = getattr(
            self._sampling_view, "flakeToImageTransform", None
        )
        if not callable(flake_to_canvas) or not callable(flake_to_image):
            return False

        canvas_to_flake, invertible = flake_to_canvas().inverted()
        if not invertible:
            return False
        canvas_position = canvas_widget.mapFromGlobal(QCursor.pos())
        flake_position = canvas_to_flake.map(canvas_position)
        image_position = flake_to_image().map(flake_position)
        self._canvas_position = (image_position.x(), image_position.y())
        return True

    def _is_canvas_click(self, watched):
        if self._canvas_widget is None:
            return False
        if not self._canvas_widget_is_root:
            return QApplication.widgetAt(QCursor.pos()) == self._canvas_widget
        widget = watched
        while widget is not None:
            if widget == self._canvas_widget:
                return True
            widget = widget.parent()
        return False

    def _sample_depth_at_cursor(self):
        entry = self._active_entry()
        if self._canvas_position is None:
            self.status.setText("Move the pointer over the depth map, then click.")
            return False

        x = int(math.floor(self._canvas_position[0]))
        y = int(math.floor(self._canvas_position[1]))
        try:
            depth_image = self._load_active_images(entry)[1]
        except (OSError, RuntimeError, ValueError) as error:
            self._set_sampling_armed(False)
            QMessageBox.critical(self, "Depth Range Slicer", str(error))
            return False
        if x < 0 or y < 0 or x >= depth_image.width() or y >= depth_image.height():
            self.status.setText("The pipette click was outside the image.")
            return False
        depth_rgba = depth_image.convertToFormat(RGBA8888)
        data = _image_bytes(depth_rgba)
        pixel_index = y * depth_rgba.bytesPerLine() + x * 4
        if data[pixel_index + 3] == 0:
            self.status.setText("That depth-map pixel is transparent; pick another.")
            return False

        gray = data[pixel_index]
        self.center_value.setValue(gray)
        self._set_sampling_armed(False)
        self._select_range(sampled_gray=gray)
        return True

    def eventFilter(self, watched, event):
        position_recorded = False
        if self._sampling_armed and event.type() in (MOUSE_MOVE, MOUSE_BUTTON_PRESS):
            position_recorded = self._record_canvas_position(watched)
        if (
            self._sampling_armed
            and event.type() == MOUSE_BUTTON_PRESS
            and event.button() == LEFT_MOUSE_BUTTON
            and self._is_canvas_click(watched)
        ):
            if not position_recorded:
                self.status.setText(
                    "Krita did not provide a usable canvas-to-image transform."
                )
                return True
            self._sample_depth_at_cursor()
            return True
        return super().eventFilter(watched, event)

    def _extract_range(self):
        self._set_sampling_armed(False)
        try:
            self._ensure_active_document()
        except RuntimeError as error:
            QMessageBox.warning(
                self,
                "Depth Range Slicer",
                str(error),
            )
            return
        entry = self._active_entry()
        selection = self.document.selection()
        if selection is None:
            QMessageBox.information(
                self,
                "Depth Range Slicer",
                "Preview the gray range first, then refine its canvas selection.",
            )
            return
        try:
            source_data = self._remaining_artwork_data(entry)
            mask = bytes(
                selection.pixelData(
                    0,
                    0,
                    self.document.width(),
                    self.document.height(),
                )
            )
            if len(mask) != self.document.width() * self.document.height():
                raise RuntimeError(
                    "Krita returned incomplete pixel data for the current selection."
                )
            extracted_data, remaining_data, extracted_count = (
                _extract_masked_pixels(source_data, mask)
            )
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            QMessageBox.critical(self, "Depth Range Slicer", str(error))
            return
        if extracted_count == 0:
            QMessageBox.information(
                self,
                "Depth Range Slicer",
                "The current selection contains no remaining artwork pixels.",
            )
            return

        source_node = entry["source_node"]
        group = entry["group"]
        sequence = entry["slice_count"] + 1
        center = self.center_value.value()
        tolerance = self.tolerance_slider.value()
        layer_name = "Depth {:03d} +/- {} ({})".format(
            center, tolerance, sequence
        )
        new_layer = None
        try:
            new_layer = self.document.createNode(layer_name, "paintlayer")
            if new_layer is None or not group.addChildNode(new_layer, source_node):
                raise RuntimeError("Krita could not add the extracted layer.")
            width = self.document.width()
            height = self.document.height()
            if not new_layer.setPixelData(extracted_data, 0, 0, width, height):
                raise RuntimeError("Krita could not write the extracted pixels.")
            new_layer.setVisible(True)
            if not source_node.setPixelData(remaining_data, 0, 0, width, height):
                raise RuntimeError("Krita could not update Remaining Artwork.")
        except (RuntimeError, TypeError, ValueError) as error:
            if new_layer is not None:
                group.removeChildNode(new_layer)
            QMessageBox.critical(self, "Depth Range Slicer", str(error))
            return

        self._clear_selection()
        self.document.refreshProjection()
        entry["slice_count"] = sequence
        self._show_current_group_only()
        self.document.setActiveNode(new_layer)
        self.status.setText(
            "Created '{}' with {} pixels from the edited selection. Show the "
            "depth map again to continue sampling.".format(
                layer_name, extracted_count
            )
        )

    def _restore_all_groups(self):
        try:
            self._ensure_active_document()
        except RuntimeError as error:
            self.status.setText(str(error))
            return
        self._restore_group_visibility()

    def _all_nodes(self):
        pending = list(self.document.rootNode().childNodes())
        while pending:
            node = pending.pop()
            yield node
            pending.extend(node.childNodes())

    def _toggle_group_collapse(self):
        groups = [node for node in self._all_nodes() if node.type() == "grouplayer"]
        collapse = not all(group.collapsed() for group in groups)
        for group in groups:
            group.setCollapsed(collapse)
        self._update_global_button_labels()

    def _toggle_all_visibility(self):
        try:
            self._ensure_active_document()
        except RuntimeError as error:
            self.status.setText(str(error))
            return
        self._set_sampling_armed(False)
        self._clear_selection()
        nodes = list(self._all_nodes())
        show = not all(node.visible() for node in nodes)
        for node in nodes:
            node.setVisible(show)
        self.document.refreshProjection()
        self._update_global_button_labels()
        self.status.setText(
            "All layers are visible." if show else "All layers are hidden."
        )

    def _update_global_button_labels(self):
        groups = [node for node in self._all_nodes() if node.type() == "grouplayer"]
        nodes = list(self._all_nodes())
        self.collapse_button.setText(
            "Expand all groups"
            if groups and all(group.collapsed() for group in groups)
            else "Collapse all groups"
        )
        self.visibility_button.setText(
            "Hide all layers"
            if nodes and all(node.visible() for node in nodes)
            else "Show all layers"
        )

    def _show_current_group_only(self):
        try:
            self._ensure_active_document()
        except RuntimeError as error:
            self.status.setText(str(error))
            return
        self._set_sampling_armed(False)
        self._clear_selection()
        selected_entries = []
        for selected_node in self._sampling_view.selectedNodes():
            node = selected_node
            while node is not None:
                entry = next(
                    (
                        candidate
                        for candidate in self._entries
                        if node == candidate["group"]
                    ),
                    None,
                )
                if entry is not None:
                    if not any(entry is selected for selected in selected_entries):
                        selected_entries.append(entry)
                    break
                node = node.parentNode()

        used_stack_selection = bool(selected_entries)
        entries_to_show = selected_entries or [self._active_entry()]
        for root_node in self.document.rootNode().childNodes():
            root_node.setVisible(
                any(root_node == entry["group"] for entry in entries_to_show)
            )
        for entry in entries_to_show:
            for child in entry["group"].childNodes():
                if child == entry["depth_node"] or child == entry["backup_node"]:
                    child.setVisible(False)
                elif (
                    child == entry["source_node"]
                    or (
                        child.name().startswith("Depth ")
                        and child.name() != "Depth Map"
                    )
                ):
                    child.setVisible(True)
                else:
                    child.setVisible(self._initial_visibility(child))
        if not used_stack_selection:
            self.document.setActiveNode(entries_to_show[0]["source_node"])
        self.document.refreshProjection()
        self._update_global_button_labels()
        names = ", ".join(entry["name"] for entry in entries_to_show)
        self.status.setText(
            "Showing only '{}' and its extracted artwork.".format(names)
        )

    def _restore_group_visibility(self):
        self._set_sampling_armed(False)
        self._clear_selection()
        for node, visible in self._visibility_snapshot:
            node.setVisible(visible)
        self.document.refreshProjection()
        self._update_global_button_labels()
        self.status.setText("Restored the layer visibility from before slicing.")

    def _capture_visibility(self):
        self._visibility_snapshot = [
            (node, node.visible()) for node in self._all_nodes()
        ]

    def _initial_visibility(self, node):
        for saved_node, visible in self._visibility_snapshot:
            if saved_node == node:
                return visible
        return node.visible()

    def closeEvent(self, event):
        self._levels_preview_timer.stop()
        self._set_sampling_armed(False)
        self._restore_group_visibility()
        event.accept()


class PairedDepthBuilder(Extension):
    def __init__(self, parent):
        super().__init__(parent)
        self._slicer_dialog = None

    def setup(self):
        pass

    def createActions(self, window):
        pair_action = window.createAction(
            "pairedDepthPsdBuilder",
            "Build Layered KRA from Artwork and Depth Maps",
            "tools/scripts",
        )
        pair_action.triggered.connect(self.run)
        manifest_action = window.createAction(
            "pairedDepthManifestBuilder",
            "Build Layered KRA from Layer Manifest",
            "tools/scripts",
        )
        manifest_action.triggered.connect(self.run_manifest)
        slicer_action = window.createAction(
            "openDepthRangeSlicer",
            "Open Depth Range Slicer for Active Document",
            "tools/scripts",
        )
        slicer_action.triggered.connect(self.open_slicer_for_active_document)

    def run(self, _checked=False):
        folder = QFileDialog.getExistingDirectory(
            None, "Select folder containing artwork and depth maps"
        )
        if not folder:
            return

        try:
            pairs = _discover_pairs(folder)
        except ValueError as error:
            QMessageBox.warning(None, "Paired Depth KRA Builder", str(error))
            return

        settings = DepthSettingsDialog()
        execute = settings.exec() if hasattr(settings, "exec") else settings.exec_()
        if not execute:
            return

        suggested_path = os.path.join(
            folder, "{}_layered.kra".format(os.path.basename(os.path.normpath(folder)))
        )
        output_path, _selected_filter = QFileDialog.getSaveFileName(
            None,
            "Save native Krita document",
            suggested_path,
            "Krita document (*.kra)",
        )
        if not output_path:
            return
        if not output_path.lower().endswith(".kra"):
            output_path += ".kra"

        try:
            interactive_slicing = settings.interactive_slicing.isChecked()
            canvas_width = 1
            canvas_height = 1
            for source_path, depth_path, _group_name in pairs:
                for image_path in (source_path, depth_path):
                    image = _load_image(image_path)
                    canvas_width = max(canvas_width, image.width())
                    canvas_height = max(canvas_height, image.height())

            with tempfile.TemporaryDirectory(prefix="paired_depth_") as temporary:
                ora_path = os.path.join(temporary, "paired_depth.ora")
                _build_ora(
                    pairs,
                    canvas_width,
                    canvas_height,
                    settings.midpoint.value(),
                    settings.band_width.value(),
                    ora_path,
                    interactive_slicing=interactive_slicing,
                )
                document = Krita.instance().openDocument(ora_path)
                if document is None:
                    raise RuntimeError("Krita could not open the generated layer stack.")
                if not document.saveAs(output_path):
                    raise RuntimeError("Krita could not save the KRA document.")
                _activate_document(document)

            if interactive_slicing:
                self._close_slicer_for_document(document)
                QMessageBox.information(
                    None,
                    "Paired Depth KRA Builder",
                    "Created native Krita document with {} image pair(s). "
                    "Use the Depth Range Slicer to separate each group:\n{}"
                    .format(len(pairs), output_path),
                )
                self._show_slicer(document, pairs)
            else:
                QMessageBox.information(
                    None,
                    "Paired Depth KRA Builder",
                    "Created native Krita document with {} image pair(s):\n{}"
                    .format(len(pairs), output_path),
                )
        except (OSError, RuntimeError, ValueError) as error:
            QMessageBox.critical(None, "Paired Depth KRA Builder", str(error))

    def run_manifest(self, _checked=False):
        manifest_path, _selected_filter = QFileDialog.getOpenFileName(
            None,
            "Select layer manifest",
            "",
            "Layer manifest (*.json)",
        )
        if not manifest_path:
            return

        try:
            canvas_width, canvas_height, records = _read_layer_manifest(manifest_path)
        except (OSError, ValueError) as error:
            QMessageBox.critical(None, "Paired Depth KRA Builder", str(error))
            return

        suggested_path = os.path.splitext(manifest_path)[0] + "_layered.kra"
        output_path, _selected_filter = QFileDialog.getSaveFileName(
            None,
            "Save native Krita document",
            suggested_path,
            "Krita document (*.kra)",
        )
        if not output_path:
            return
        if not output_path.lower().endswith(".kra"):
            output_path += ".kra"

        try:
            with tempfile.TemporaryDirectory(prefix="paired_depth_") as temporary:
                ora_path = os.path.join(temporary, "paired_depth.ora")
                _build_ora(
                    records,
                    canvas_width,
                    canvas_height,
                    128,
                    0,
                    ora_path,
                    interactive_slicing=True,
                )
                document = Krita.instance().openDocument(ora_path)
                if document is None:
                    raise RuntimeError("Krita could not open the generated layer stack.")
                if not document.saveAs(output_path):
                    raise RuntimeError("Krita could not save the KRA document.")
                _activate_document(document)

            self._close_slicer_for_document(document)
            QMessageBox.information(
                None,
                "Paired Depth KRA Builder",
                "Created native Krita document with {} groups. Use the Depth Range "
                "Slicer to separate each group interactively:\n{}".format(
                    len(records), output_path
                ),
            )
            self._show_slicer(document, records)
        except (OSError, RuntimeError, ValueError) as error:
            QMessageBox.critical(None, "Paired Depth KRA Builder", str(error))

    def open_slicer_for_active_document(self, _checked=False):
        document = Krita.instance().activeDocument()
        if document is None:
            QMessageBox.warning(
                None,
                "Depth Range Slicer",
                "Open a Krita document before opening the slicer.",
            )
            return
        try:
            records = _slicer_records_from_document(document)
        except ValueError as error:
            QMessageBox.warning(None, "Depth Range Slicer", str(error))
            return
        if records:
            self._show_slicer(document, records)
            return

        legacy_groups = _legacy_slicer_groups(document)
        if legacy_groups:
            yes_button = (
                QMessageBox.StandardButton.Yes
                if hasattr(QMessageBox, "StandardButton")
                else QMessageBox.Yes
            )
            no_button = (
                QMessageBox.StandardButton.No
                if hasattr(QMessageBox, "StandardButton")
                else QMessageBox.No
            )
            answer = QMessageBox.question(
                None,
                "Prepare older depth-band document",
                "Found {} group(s) with Depth Map, Original, and fixed depth "
                "bands. The slicer will add Remaining Artwork copies, preserve "
                "the original layers, and hide the old band layers. Continue?"
                .format(len(legacy_groups)),
                yes_button | no_button,
                no_button,
            )
            if answer != yes_button:
                return
            try:
                _prepare_legacy_groups(document, legacy_groups)
                self._show_slicer(
                    document, _slicer_records_from_document(document)
                )
            except (RuntimeError, ValueError) as error:
                QMessageBox.critical(None, "Depth Range Slicer", str(error))
            return

        layers = _document_paint_layers(document)
        if len(layers) < 2:
            QMessageBox.warning(
                None,
                "Depth Range Slicer",
                "This document has fewer than two paint layers to map. Add an "
                "artwork layer and a grayscale depth-map layer, then try again.",
            )
            return
        dialog = ColdStartSetupDialog(document)
        execute = dialog.exec() if hasattr(dialog, "exec") else dialog.exec_()
        if not execute:
            return
        try:
            _prepare_mapped_groups(document, dialog.mappings())
            self._show_slicer(
                document, _slicer_records_from_document(document)
            )
        except (RuntimeError, ValueError) as error:
            QMessageBox.critical(None, "Depth Range Slicer", str(error))

    def _show_slicer(self, document, records):
        if self._slicer_dialog is not None:
            if (
                self._slicer_dialog.document is document
                or _same_document_file(self._slicer_dialog.document, document)
            ):
                if not self._slicer_dialog.isVisible():
                    self._slicer_dialog._capture_visibility()
                    self._slicer_dialog.show()
                    self._slicer_dialog._prepare_active_group()
                self._slicer_dialog.raise_()
                self._slicer_dialog.activateWindow()
                return
            self._close_slicer_for_document(document)

        self._slicer_dialog = DepthSlicerDialog(
            document,
            records,
            QApplication.activeWindow(),
        )
        self._slicer_dialog.show()

    def _close_slicer_for_document(self, document):
        if self._slicer_dialog is None:
            return
        if (
            self._slicer_dialog.document is document
            or _same_document_file(self._slicer_dialog.document, document)
        ):
            return
        self._slicer_dialog.close()
        self._slicer_dialog = None


Krita.instance().addExtension(PairedDepthBuilder(Krita.instance()))
