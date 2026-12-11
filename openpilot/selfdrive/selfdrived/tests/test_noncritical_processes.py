"""Song PLUS: a process in selfdrived's NONCRITICAL_PROCESSES (the dos fan keeper) that is not running is logged
(process_not_running) but raises no processNotRunning, which would block engagement and soft-disable while engaged:
if the keeper ever exits, the dos returns the fan to its 30 % fallback by itself. Checked on selfdrived.py's source,
evaluating its own conditions: importing it needs the whole stack."""
import ast
import os
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
SELFDRIVED = os.path.join(HERE, "..", "selfdrived.py")
PROCESS_CONFIG = os.path.join(HERE, "..", "..", "..", "system", "manager", "process_config.py")


def parse(path):
  with open(path) as f:
    return ast.parse(f.read(), path)


def module_constant(tree, name):
  for node in tree.body:
    if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
      return ast.literal_eval(node.value)
  raise AssertionError(f"{name} is not defined at module level")


def method(tree, cls, name):
  for node in tree.body:
    if isinstance(node, ast.ClassDef) and node.name == cls:
      for f in node.body:
        if isinstance(f, ast.FunctionDef) and f.name == name:
          return f
  raise AssertionError(f"{cls}.{name} not found")


def body_mentions(node, attr):
  return any(isinstance(n, ast.Attribute) and n.attr == attr or isinstance(n, ast.Constant) and n.value == attr
             for stmt in node.body for n in ast.walk(stmt))


def the_if(func, attr):
  """the outermost if statement whose body acts on attr (there must be exactly one)"""
  ifs = [n for n in ast.walk(func) if isinstance(n, ast.If) and body_mentions(n, attr)]
  inner = {id(m) for n in ifs for stmt in n.body for m in ast.walk(stmt) if m is not n}
  outer = [n for n in ifs if id(n) not in inner]
  assert len(outer) == 1, f"{len(outer)} if statements act on {attr}"
  return outer[0]


class TestNoncriticalProcesses(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    cls.tree = parse(SELFDRIVED)
    cls.noncritical = module_constant(cls.tree, "NONCRITICAL_PROCESSES")
    cls.update_events = method(cls.tree, "SelfdriveD", "update_events")

  def condition(self, attr, not_running, manager_frames=100):
    test = ast.Expression(body=self.the_test(attr))
    code = compile(ast.fix_missing_locations(test), SELFDRIVED, "eval")
    fake_self = SimpleNamespace(sm=SimpleNamespace(recv_frame={'managerState': manager_frames}))
    return bool(eval(code, {"NONCRITICAL_PROCESSES": self.noncritical, "len": len},
                     {"self": fake_self, "not_running": set(not_running)}))

  def the_test(self, attr):
    return the_if(self.update_events, attr).test

  def test_only_the_dos_fan_keeper(self):
    self.assertEqual(self.noncritical, {"dos_fan_keeper"})

  def test_the_keeper_alone_raises_no_event(self):
    self.assertFalse(self.condition("processNotRunning", {"dos_fan_keeper"}))
    self.assertFalse(self.condition("processNotRunning", set()))

  def test_any_other_process_still_raises_it(self):
    self.assertTrue(self.condition("processNotRunning", {"modeld"}))
    self.assertTrue(self.condition("processNotRunning", {"dos_fan_keeper", "pandad"}))
    self.assertFalse(self.condition("processNotRunning", {"modeld"}, manager_frames=0))   # as before: no managerState yet

  def test_the_keeper_is_still_logged(self):
    self.assertTrue(self.condition("process_not_running", {"dos_fan_keeper"}))

  def test_each_noncritical_process_is_a_registered_process(self):
    names = {n.args[0].value for n in ast.walk(parse(PROCESS_CONFIG))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id.endswith("Process")
             and n.args and isinstance(n.args[0], ast.Constant)}
    self.assertIn("pandad", names)
    self.assertLessEqual(self.noncritical, names)


if __name__ == "__main__":
  unittest.main()
