import logging
from sketchformat.common import Size
from sketchformat.layer_common import *
from sketchformat.layer_group import FlexDirection, RulerData
from sketchformat.layer_shape import *
from sketchformat.style import *
from sketchformat.document import Swatch
from .errors import *
from typing import Optional, Sequence, Tuple, TypedDict

from . import positioning, style, prototype, utils, variable
from .context import context

SUPPORTED_INHERIT_STYLES = {
    "inheritFillStyleID": ("fillPaints",),
    "inheritFillStyleIDForStroke": (),  # Special cased below
    "inheritStrokeStyleID": (),  # Unused?
    "inheritTextStyleID": (
        "fontName",
        "textCase",
        "fontSize",
        "textDecoration",
        "letterSpacing",
        "lineHeight",
        "paragraphSpacing",
    ),
    "inheritExportStyleID": (),  # Unused?
    "inheritEffectStyleID": ("blurs", "shadows"),
    "inheritGridStyleID": ("layoutGrids"),
    "inheritFillStyleIDForBackground": (),  # Unused?
}

# The keys a node references the style of its paints by: the inherit* key older files
# use, and the style ref newer ones use instead, which holds the style's guid, the key
# of a library style, or both
PAINT_STYLE_KEYS = {
    "fillPaints": ("inheritFillStyleID", "styleIdForFill"),
    "strokePaints": ("inheritFillStyleIDForStroke", "styleIdForStrokeFill"),
}

# The style ref that replaces each inherit* key
STYLE_REF_KEYS = dict(PAINT_STYLE_KEYS.values())


class _ContainerInformation(TypedDict):
    horizontalRulerData: RulerData
    verticalRulerData: RulerData
    includeBackgroundColorInExport: bool


def container_information() -> _ContainerInformation:
    """Fields the top-level container kinds write, which a plain group leaves out.

    MSLayerGroup carries these for every group, but Sketch omits any property equal to
    its default when encoding, so a plain group's output has no trace of them. Group
    defaults them to None to match that, which means every container sets them here:
    frames, and symbol masters via symbol.py.
    """
    return {
        "horizontalRulerData": RulerData(),
        "verticalRulerData": RulerData(),
        # Still live on MSLayerGroup. True is both correct here, since the fill really
        # does come from the fig file, and the model's own default.
        "includeBackgroundColorInExport": True,
    }


class _Masking(TypedDict):
    shouldBreakMaskChain: bool
    hasClippingMask: bool
    clippingMaskMode: ClippingMaskMode


class _BaseLayer(positioning._Positioning, prototype._Flow):
    do_objectID: str
    name: str
    booleanOperation: BooleanOperation
    exportOptions: ExportOptions
    isFixedToViewport: bool
    prototypeScrolling: PrototypeScrolling
    isLocked: bool
    isVisible: bool
    layerListExpandedType: LayerListStatus
    nameIsFixed: bool
    resizingConstraint: int
    horizontalPins: int
    verticalPins: int
    resizingType: ResizeType
    minSize: Size
    maxSize: Size
    isTemplate: bool


def base_layer(fig_node: dict) -> _BaseLayer:
    # TODO: Hack for groups that only contain non-visible items
    if math.isnan(fig_node["size"]["x"]):
        fig_node["size"] = {"x": 1, "y": 1}

    return {
        "do_objectID": utils.gen_object_id(fig_node["guid"]),
        "name": fig_node["name"],
        "booleanOperation": BooleanOperation.NONE,
        "exportOptions": export_options(fig_node.get("exportSettings", [])),
        **positioning.convert(fig_node),  # type: ignore
        "isFixedToViewport": prototype.is_fixed_to_viewport(fig_node),
        "prototypeScrolling": prototype.prototype_scrolling(fig_node),
        "isLocked": fig_node.get("locked", False),
        "isVisible": fig_node.get("visible", True),
        "layerListExpandedType": LayerListStatus.COLLAPSED,
        "nameIsFixed": False,
        "resizingType": ResizeType.STRETCH,
        "horizontalPins": pinning_value(fig_node.get("horizontalConstraint", "MIN")),
        "verticalPins": pinning_value(fig_node.get("verticalConstraint", "MIN")),
        "horizontalSizing": horizontal_sizing_behaviour(fig_node),
        "verticalSizing": vertical_sizing_behaviour(fig_node),
        "flexItem": flex_item(fig_node),
        "minSize": min_size(fig_node),
        "maxSize": max_size(fig_node),
        **prototype.convert_flow(fig_node),  # type: ignore
        "isTemplate": False,
    }


class _BaseStyled(_BaseLayer, _Masking):
    style: Style


def base_styled(fig_node: dict) -> _BaseStyled:
    obj: _BaseShape = {
        **base_layer(fig_node),  # type: ignore
        **masking(fig_node),  # type: ignore
        "style": process_styles(fig_node),
    }

    if (
        obj["hasClippingMask"]
        and obj["clippingMaskMode"] == ClippingMaskMode.OUTLINE
        and not fig_node.get("f2s_cropped_image")
    ):
        # Outline mask behave differently in fig files and Sketch in regard to fill/stroke colors
        # Remove fill
        obj["style"].fills = []
        # TODO: If we have stroke, we should remove it and enlarge ourselves to occupy that space
        # which is quite tricky in things like shapePaths. This should be pretty rare in practice

    return obj


class _BaseShape(_BaseStyled):
    pointRadiusBehaviour: PointRadiusBehaviour


def point_radius_behaviour(fig_node: dict) -> PointRadiusBehaviour:
    """Map Figma corner smoothing onto Sketch's smooth-corner behavior flag."""
    # Sketch still uses the smooth-corner behaviour flag alongside the exact smoothing amount.
    return (
        PointRadiusBehaviour.V1_SMOOTH
        if style.normalized_corner_smoothing(fig_node) > 0
        else PointRadiusBehaviour.V1
    )


def base_shape(fig_node: dict) -> _BaseShape:
    return {
        **base_styled(fig_node),  # type: ignore
        "pointRadiusBehaviour": point_radius_behaviour(fig_node),
    }


def inherited_style_id(fig_node: dict, inherit_style: str) -> Optional[Sequence[int]]:
    """The guid of the style a node uses, from its style ref or else from inherit_style.

    Figma keeps the style ref up to date, while inherit_style can be stale where both
    are set, so the style ref decides, even when it marks the style as detached.
    """
    ref_key = STYLE_REF_KEYS.get(inherit_style)
    style_ref = fig_node.get(ref_key) if ref_key else None
    if style_ref is None:
        inherit_node_id = fig_node.get(inherit_style)
        return None if utils.is_invalid_ref(inherit_node_id) else inherit_node_id

    if utils.is_invalid_style_ref(style_ref):
        return None

    fig_style = context.fig_node_by_ref(style_ref)
    if fig_style is None:
        utils.log_conversion_warning("CMP001", fig_node)
        return None

    return fig_style["guid"]


def fill_style(fig_node: dict) -> Tuple[Optional[dict], Optional[Swatch]]:
    """The fill style a node uses, if any, and its swatch where the style converts to one."""
    style_id = inherited_style_id(fig_node, "inheritFillStyleID")
    if style_id is None:
        return None, None

    try:
        return context.component(style_id)
    except (Fig2SketchWarning, KeyError):
        return None, None


def process_styles(fig_node: dict) -> Style:
    # First we apply any overrides that we may have (from inherit* properties, or the
    # style refs that replace some of them). If any of them can be linked as a shared
    # style, we keep track of them to add the IDs at the end
    components = {}
    for inherit_style, copy_keys in SUPPORTED_INHERIT_STYLES.items():
        inherit_node_id = inherited_style_id(fig_node, inherit_style)
        if inherit_node_id is None:
            continue

        try:
            inherit_node, sketch_component = context.component(inherit_node_id)
        except KeyError:
            utils.log_conversion_warning("CMP001", fig_node)
            continue

        if inherit_style == "inheritFillStyleIDForStroke":
            fig_node["strokePaints"] = inherit_node["fillPaints"]
        elif inherit_style is not None:
            for key in copy_keys:
                if key in inherit_node:
                    fig_node[key] = inherit_node[key]
        else:
            logging.warning(f"Unsupported {inherit_style}, it will not be copied")

        if sketch_component:
            components[inherit_style] = sketch_component

    st = style.convert(fig_node)

    # Each fill and border comes from one paint, so link it to the variable that paint is
    # bound to, if any. A layer using a fill style has the style's paints copied in above,
    # so a style bound to a variable links to that variable here. A style that isn't
    # bound has a swatch of its own instead, which replaces the first fill or border's
    # colour after these loops
    for sketch_fill, fig_paint in zip(st.fills, fig_node.get("fillPaints", [])):
        sketch_fill.color = variable.linked_color(
            sketch_fill.color, fig_paint, variable.ancestors(fig_node)
        )
    for sketch_border, fig_paint in zip(st.borders, fig_node.get("strokePaints", [])):
        sketch_border.color = variable.linked_color(
            sketch_border.color, fig_paint, variable.ancestors(fig_node)
        )

    for key, value in components.items():
        if key == "inheritFillStyleID":
            st.fills[0].color = value.value
        elif key == "inheritFillStyleIDForStroke":
            st.borders[0].color = value.value
        else:
            logging.error(f"Unexpected component for {key}")

    return st


def export_options(fig_export_settings: dict) -> ExportOptions:
    return ExportOptions(
        exportFormats=[
            ExportFormat(
                fileFormat=s["imageType"].lower(),
                name=s["suffix"],
                **export_scale(s["constraint"]),
            )
            for s in fig_export_settings
        ]
    )


class _ExportScale(TypedDict):
    absoluteSize: int
    scale: float
    visibleScaleType: VisibleScaleType


def export_scale(fig_constraint: dict) -> _ExportScale:
    match fig_constraint:
        case {"type": "CONTENT_SCALE", "value": scale}:
            return {
                "absoluteSize": 0,
                "scale": scale,
                "visibleScaleType": VisibleScaleType.SCALE,
            }
        case {"type": "CONTENT_WIDTH", "value": size}:
            return {
                "absoluteSize": size,
                "scale": 0,
                "visibleScaleType": VisibleScaleType.WIDTH,
            }
        case {"type": "CONTENT_HEIGHT", "value": size}:
            return {
                "absoluteSize": size,
                "scale": 0,
                "visibleScaleType": VisibleScaleType.HEIGHT,
            }
        case _:
            logging.warning("Unknown export scale")
            return {
                "absoluteSize": 0,
                "scale": 1,
                "visibleScaleType": VisibleScaleType.SCALE,
            }


# BCPinSet is a bitfield:
BC_PIN_SET = {
    "MIN": 1,
    "CENTER": 0,
    "MAX": 4,
    "STRETCH": 5,  # All fixed
    "SCALE": 0,  # All free
}


def pinning_value(fig_value: str) -> int:
    return BC_PIN_SET[fig_value]


CLIPPING_MODE = {
    "ALPHA": ClippingMaskMode.ALPHA,
    "OUTLINE": ClippingMaskMode.OUTLINE,
}


def masking(fig_node: dict) -> _Masking:
    mask_type = fig_node.get("maskType", "ALPHA")
    if mask_type not in CLIPPING_MODE:
        # Sketch only supports alpha and outline masks, so a luminance mask uses alpha
        utils.log_conversion_warning("MASK001", fig_node, props=mask_type)
        mask_type = "ALPHA"

    return {
        "shouldBreakMaskChain": False,
        "hasClippingMask": bool(fig_node.get("mask")),
        "clippingMaskMode": CLIPPING_MODE[mask_type],
    }


def parent_stack_mode(fig_node: dict) -> Optional[FlexDirection]:
    # Get parent node if it exists
    parent = None
    if fig_node.get("parent"):
        parent = context.fig_node(fig_node["parent"]["guid"])

    # Return stack mode if parent has one
    if parent and utils.has_auto_layout(parent):
        if parent.get("stackMode") == "VERTICAL":
            return FlexDirection.VERTICAL
        else:
            return FlexDirection.HORIZONTAL

    return None


def flex_item(fig_node: dict) -> Optional[FlexItem]:
    if fig_node.get("stackPositioning") == "ABSOLUTE":
        return FlexItem(ignoreLayout=True)

    return None


def min_size(fig_node: dict) -> Size:
    # Figma only stores these in auto-layout contexts; when absent we default to {0, 0}.
    return _size(fig_node.get("minSize")) or Size(0, 0)


def max_size(fig_node: dict) -> Size:
    return _size(fig_node.get("maxSize")) or Size(0, 0)


def _size(fig_size: Optional[dict]) -> Optional[Size]:
    # Figma stores sizes as {"value": {"x": width, "y": height}}. An unset axis
    # is 0 for min and Infinity for max. Sketch uses 0 for both to mean "no
    # constraint".
    if not fig_size:
        return None

    value = fig_size.get("value")
    if not value:
        return None

    return Size(_finite(value.get("x", 0)), _finite(value.get("y", 0)))


def _finite(value: float) -> float:
    return 0 if math.isinf(value) or math.isnan(value) else value


def horizontal_sizing_behaviour(fig_node: dict) -> SizingBehaviour:
    parent_mode = parent_stack_mode(fig_node)
    self_mode = fig_node.get("stackMode", None)

    # Check for RELATIVE sizing behavior
    if fig_node.get("horizontalConstraint") == "SCALE":
        return SizingBehaviour.RELATIVE

    # Check for FILL sizing behavior
    is_fill = (
        parent_mode == FlexDirection.VERTICAL and fig_node.get("stackChildAlignSelf") == "STRETCH"
    ) or (parent_mode == FlexDirection.HORIZONTAL and fig_node.get("stackChildPrimaryGrow"))
    if is_fill:
        return SizingBehaviour.FILL

    # Check for FIT sizing behavior
    if fig_node.get("textAutoResize") == "WIDTH_AND_HEIGHT":
        return SizingBehaviour.FIT

    counter_sizing_fits = (
        self_mode == "VERTICAL"
        and fig_node.get("stackCounterSizing") == "RESIZE_TO_FIT_WITH_IMPLICIT_SIZE"
    )
    if counter_sizing_fits:
        return SizingBehaviour.FIT

    # Check for FIXED sizing behavior
    if self_mode == "HORIZONTAL" and fig_node.get("stackPrimarySizing") == "FIXED":
        return SizingBehaviour.FIXED

    # Default behavior based on stack mode
    return SizingBehaviour.FIT if self_mode == "HORIZONTAL" else SizingBehaviour.FIXED


def vertical_sizing_behaviour(fig_node: dict) -> SizingBehaviour:
    parent_mode = parent_stack_mode(fig_node)
    self_mode = fig_node.get("stackMode", None)

    # Check for RELATIVE sizing behavior
    if fig_node.get("verticalConstraint") == "SCALE":
        return SizingBehaviour.RELATIVE

    # Check for FILL sizing behavior
    is_fill = (
        parent_mode == FlexDirection.HORIZONTAL
        and fig_node.get("stackChildAlignSelf") == "STRETCH"
    ) or (parent_mode == FlexDirection.VERTICAL and fig_node.get("stackChildPrimaryGrow"))
    if is_fill:
        return SizingBehaviour.FILL

    # Check for FIT sizing behavior
    if fig_node.get("textAutoResize") == "HEIGHT":
        return SizingBehaviour.FIT

    counter_sizing_fits = (
        self_mode == "HORIZONTAL"
        and fig_node.get("stackCounterSizing") == "RESIZE_TO_FIT_WITH_IMPLICIT_SIZE"
    )
    if counter_sizing_fits:
        return SizingBehaviour.FIT

    # Check for FIXED sizing behavior
    if self_mode == "VERTICAL" and fig_node.get("stackPrimarySizing") == "FIXED":
        return SizingBehaviour.FIXED

    # Default behavior based on stack mode
    return SizingBehaviour.FIT if self_mode == "VERTICAL" else SizingBehaviour.FIXED
