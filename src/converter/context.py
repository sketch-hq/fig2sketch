import logging
from urllib.error import HTTPError
from . import component, page, font
from .config import config
from .errors import Fig2SketchWarning
from sketchformat.document import Swatch
from sketchformat.layer_common import AbstractLayer
from sketchformat.layer_group import Page
from sketchformat.prototype import FlowConnection
from typing import Sequence, Tuple, Optional, Dict, IO, List, Set


def find_node_ids(node: Optional[dict]) -> List[Sequence[int]]:
    if not node:
        return []

    found = [node["guid"]]
    for child in node.get("children", []):
        found += find_node_ids(child)

    return found


def find_symbols(node: Optional[dict]) -> List[Sequence[int]]:
    if not node:
        return []

    if node["type"] == "SYMBOL":
        return [node["guid"]]

    found = []
    for child in node.get("children", []):
        found += find_symbols(child)

    return found


class Context:
    def __init__(self) -> None:
        # init() is what sets a document up, but tests build nodes without it, and
        # get_node_type consults this for every node
        self._promoted_sections: Set[Sequence[int]] = set()
        self._overlay_destinations: Set[Sequence[int]] = set()
        self._opened_overlays: Set[Sequence[int]] = set()
        self._swapped_in_by: Dict[Sequence[int], List[dict]] = {}
        self._flows: List[Tuple[dict, FlowConnection]] = []

    def init(
        self, components_page: Optional[dict], id_map: Dict[Sequence[int], dict], color_space: str
    ) -> None:
        self._color_space = color_space
        self._sketch_components: Dict[Sequence[int], Optional[Swatch]] = {}
        self._variable_swatches: Dict[Sequence[int], Dict[Tuple[int, ...], Swatch]] = {}
        self._variable_modes: Dict[Sequence[int], List[dict]] = {}
        self.symbols_page: Optional[Page] = None
        self._node_by_id = id_map
        self._used_fonts: Dict[Tuple[str, str], Tuple[IO[bytes], str]] = {}
        # A failed webfont request is remembered for the rest of the document, not beyond
        font.reset_webfont_state()
        self._component_symbols = (
            {s: False for s in find_symbols(components_page)} if components_page else {}
        )
        self._component_nodes: Set[Sequence[int]] = set(find_node_ids(components_page))
        self._converted_component_sets: Set[Sequence[int]] = set()
        self._promoted_sections = set()
        self._overlay_destinations = set()
        self._opened_overlays = set()
        self._swapped_in_by = {}
        self._flows = []
        self._node_by_key = {
            node["key"]: node for node in id_map.values() if isinstance(node.get("key"), str)
        }

        # Where to position symbols of the specified width
        # width -> (x, y)
        self._symbol_position: Dict[float, List[float]] = {0.0: [0.0, 0.0]}

    def color_space(self) -> int:
        return 2 if self._color_space == "DISPLAY_P3" else 1

    def component(self, cid: Sequence[int]) -> Tuple[dict, Optional[Swatch]]:
        fig_component = self.fig_node(cid)

        # See if we can convert this component to a Sketch swatch, remembering when we
        # can't too
        if cid in self._sketch_components:
            sketch_component = self._sketch_components[cid]
        else:
            sketch_component = component.convert(fig_component)
            self._sketch_components[cid] = sketch_component

        return fig_component, sketch_component

    def variable_swatches(self, fig_variable: dict) -> Dict[Tuple[int, ...], Swatch]:
        """The swatches of a colour variable, by the ID of the mode each is for."""
        vid = fig_variable["guid"]
        swatches = self._variable_swatches.get(vid)
        if swatches is None:
            # Converting a variable looks up the nodes it refers to through the context
            from . import variable

            swatches = variable.convert(fig_variable)
            self._variable_swatches[vid] = swatches

        return swatches

    def variable_modes(self, fig_collection: dict) -> List[dict]:
        """The modes of a variable collection in the order Figma shows them.

        That can differ from the order they are stored in. The first is the collection's
        default.
        """
        cid = fig_collection["guid"]
        modes = self._variable_modes.get(cid)
        if modes is None:
            modes = sorted(
                fig_collection.get("variableSetModes", []),
                key=lambda mode: mode.get("sortPosition", ""),
            )
            self._variable_modes[cid] = modes

        return modes

    def sketch_components(self) -> List[Swatch]:
        variable_swatches = [
            s for swatches in self._variable_swatches.values() for s in swatches.values()
        ]
        style_swatches = [s for s in self._sketch_components.values() if s is not None]
        return style_swatches + variable_swatches

    def add_symbol(self, sketch_symbol: AbstractLayer) -> None:
        if not self.symbols_page:
            self.symbols_page = page.symbols_page()

        self.symbols_page.layers.append(sketch_symbol)
        self._position_symbol(sketch_symbol)

    def fig_node(self, fid: Sequence[int]) -> dict:
        if fid in self._node_by_id:
            return self._node_by_id[fid]
        else:
            raise Fig2SketchWarning("NOD001")

    def add_fig_node(self, fig_node: dict) -> None:
        """Lets a node made during conversion, like a detached copy, be found by its guid."""
        self._node_by_id[fig_node["guid"]] = fig_node

    def fig_node_by_key(self, key: str) -> dict:
        if key in self._node_by_key:
            return self._node_by_key[key]
        else:
            raise Fig2SketchWarning("NOD001")

    def fig_node_by_ref(self, ref: dict) -> Optional[dict]:
        """Finds the node a style or variable reference points at.

        A reference holds the key of a node from a library, the guid of a node in this
        file, or both, in which case the key is tried first.
        """
        asset_ref = ref.get("assetRef")
        if asset_ref is not None:
            try:
                return self.fig_node_by_key(asset_ref["key"])
            except (Fig2SketchWarning, KeyError):
                pass

        guid = ref.get("guid")
        if guid is not None:
            try:
                return self.fig_node(tuple(guid))
            except Fig2SketchWarning:
                pass

        return None

    def record_font(self, fig_font_name):
        font_descriptor = (fig_font_name["family"], fig_font_name["style"])
        font_info = self._used_fonts.get(font_descriptor)
        if font_info:
            return font_info[1]

        try:
            font_file, font_name = font.get_webfont(*font_descriptor)
        except Exception as e:
            font_file = None
            postscript = fig_font_name["postscript"]
            if postscript:
                font_name = postscript
            else:
                font_name = f"{fig_font_name['family']}-{fig_font_name['style']}"

            not_found = isinstance(e, font.FontNotFoundError) or (
                isinstance(e, HTTPError) and (e.code == 404 or e.code == 400)
            )
            if not not_found:
                logging.warning(f"Could not download font {font_descriptor}: {e}")
            elif postscript:
                logging.debug(
                    f"Font {font_descriptor} not found on Google Fonts, using {postscript}"
                )
            else:
                logging.warning(f"Could not find font {font_descriptor} via Google Fonts")

        self._used_fonts[font_descriptor] = (font_file, font_name)
        return font_name

    def used_fonts(self) -> Dict[Tuple[str, str], Tuple[IO[bytes], str]]:
        return self._used_fonts

    def register_flow(self, fig_node: dict, flow: FlowConnection) -> None:
        """Remembers which fig node a converted flow came from.

        Whether a link is valid depends on what its destination turns into, which is
        only known once every page has been converted. Keeping the source node here
        lets that later pass name the layer it warns about.
        """
        self._flows.append((fig_node, flow))

    def flows(self) -> List[Tuple[dict, FlowConnection]]:
        return self._flows

    def promote_to_section(self, gid: Sequence[int]) -> None:
        self._promoted_sections.add(gid)

    def is_promoted_to_section(self, gid: Sequence[int]) -> bool:
        return gid in self._promoted_sections

    def mark_overlay_destination(
        self, gid: Sequence[int], swapped_in_by: Optional[dict] = None
    ) -> None:
        """Records a frame a link opens as an overlay, or, if swapped_in_by is given,
        swaps in for the overlay that fig node sits in."""
        self._overlay_destinations.add(gid)
        if swapped_in_by is None:
            self._opened_overlays.add(gid)
        else:
            self._swapped_in_by.setdefault(gid, []).append(swapped_in_by)

    def is_overlay_destination(self, gid: Sequence[int]) -> bool:
        return gid in self._overlay_destinations

    def swapped_in_by(self, gid: Sequence[int]) -> List[dict]:
        """The fig nodes whose links swap the overlay in, if no link opens it directly."""
        return [] if gid in self._opened_overlays else self._swapped_in_by.get(gid, [])

    def is_component_page_symbol(self, sid: Sequence[int]) -> bool:
        return sid in self._component_symbols

    def component_set_for_symbol(self, sid: Sequence[int]) -> Optional[dict]:
        if not config.import_variants:
            return None

        if sid not in self._component_symbols:
            return None

        symbol = self.fig_node(sid)
        parent_id = symbol.get("parent", {}).get("guid")
        if parent_id not in self._component_nodes:
            return None

        parent = self.fig_node(parent_id)
        if parent.get("isStateGroup", False):
            return parent

        return None

    def find_symbol(self, sid: Sequence[int]) -> dict:
        symbol = self.fig_node(sid)
        sid = symbol["guid"]

        if not self._component_symbols.get(sid, True):
            # The symbol is in the component page and has not been converted yet, do it now
            from . import tree

            component_set = self.component_set_for_symbol(sid)
            if component_set:
                component_set_id = component_set["guid"]
                if component_set_id not in self._converted_component_sets:
                    self.add_symbol(tree.convert_node(component_set, ""))
                    self._converted_component_sets.add(component_set_id)
                    for child_symbol_id in find_symbols(component_set):
                        self._component_symbols[child_symbol_id] = True
            else:
                tree.convert_node(symbol, "")
                self._component_symbols[sid] = True

        return symbol

    def _position_symbol(self, sketch_symbol: AbstractLayer) -> None:
        # Mimics Sketch positioning algorithm:
        #   All symbols of the same width go in the same column
        #   Each different width goes into a new column
        frame = sketch_symbol.frame
        width = frame.width

        position = self._symbol_position.get(width)
        if position:
            # Already have a column for this width, add it at the bottom
            frame.x = position[0]
            frame.y = position[1]
            position[1] += frame.height + 100
        else:
            # Create a new column at the end
            [last_width, [x, _]] = max(self._symbol_position.items(), key=lambda item: item[1][0])
            new_x = x + last_width + 100
            frame.x = new_x
            frame.y = 0
            self._symbol_position[width] = [new_x, frame.height + 100]


context = Context()
