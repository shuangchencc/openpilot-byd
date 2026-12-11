"""The Song PLUS AR onroad view on upstream's raylib_nb UI (0.11.3, CPU renderer).

Changes written against the old UI stack (pyray + GL shaders) still merge cleanly into these files, and a name that
raylib_nb no longer has only fails when the onroad view first draws it, in the car. This catches that on a Mac:
no old-stack modules, no old helpers, and every rl.<name> must exist in raylib_nb.
"""
import ast
import unittest
from pathlib import Path

ONROAD = Path(__file__).resolve().parents[1] / "onroad"
FILES = sorted(ONROAD.glob("ar_*.py")) + [ONROAD / n for n in ("augmented_road_view.py", "lane_offset_slider.py", "feedback_recorder.py")]

OLD_MODULES = {
  "pyray": "raylib_nb",
  "openpilot.system.ui.lib.shader_polygon": "openpilot.system.ui.lib.polygon (draw_polygon, Gradient)",
}
OLD_ATTRIBUTES = {
  "started_frame": "ui_state.received_since_started(service)",
  "get_alert": "the module function alert_renderer.get_alert(sm)",
}
# in raylib_nb, but nothing for a CPU renderer: no render textures, shaders or mipmaps (see pyproject.toml banned-api)
CPU_UNSUITABLE = {"load_render_texture", "begin_texture_mode", "load_shader_from_memory", "gen_texture_mipmaps",
                  "TEXTURE_FILTER_TRILINEAR"}


def rl_paths(tree: ast.AST):
  """('draw_ring',), ('TextureFilter', 'TEXTURE_FILTER_BILINEAR'), ... for every rl.<...> chain, with its line"""
  for node in ast.walk(tree):
    if isinstance(node, ast.Attribute) and not isinstance(getattr(node, "parent", None), ast.Attribute):
      path, n = [], node
      while isinstance(n, ast.Attribute):
        path.append(n.attr)
        n = n.value
      if isinstance(n, ast.Name) and n.id == "rl":
        yield tuple(reversed(path)), node.lineno


def parse(f: Path) -> ast.AST:
  tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
  for node in ast.walk(tree):
    for child in ast.iter_child_nodes(node):
      setattr(child, "parent", node)  # noqa: B010
  return tree


class TestARRaylibNb(unittest.TestCase):
  def test_files_found(self):
    self.assertGreaterEqual(len(FILES), 10)
    for f in FILES:
      self.assertTrue(f.exists(), f)

  def test_no_old_stack_modules(self):
    for f in FILES:
      for node in ast.walk(parse(f)):
        if isinstance(node, ast.Import):
          names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
          names = [node.module]
        else:
          continue
        for name in names:
          self.assertNotIn(name, OLD_MODULES, f"{f.name}:{node.lineno} imports {name}, use {OLD_MODULES.get(name)}")

  def test_no_old_attributes(self):
    for f in FILES:
      for node in ast.walk(parse(f)):
        if isinstance(node, ast.Attribute) and node.attr in OLD_ATTRIBUTES:
          self.fail(f"{f.name}:{node.lineno} uses .{node.attr}, use {OLD_ATTRIBUTES[node.attr]}")

  def test_rl_names_exist_in_raylib_nb(self):
    try:
      import raylib_nb as rl
    except ImportError as e:  # e.g. RAYLIB_BACKEND=headless on a Mac, whose wheel has the desktop backend only
      raise unittest.SkipTest(f"raylib_nb not importable here: {e}") from e
    used = 0
    for f in FILES:
      for path, line in rl_paths(parse(f)):
        used += 1
        obj = rl
        for i, name in enumerate(path):
          self.assertNotIn(name, CPU_UNSUITABLE, f"{f.name}:{line} rl.{'.'.join(path)}: not for raylib_nb's CPU renderer")
          self.assertTrue(hasattr(obj, name), f"{f.name}:{line} rl.{'.'.join(path[:i + 1])} does not exist in raylib_nb")
          obj = getattr(obj, name)
    self.assertGreater(used, 50)


if __name__ == "__main__":
  unittest.main()
