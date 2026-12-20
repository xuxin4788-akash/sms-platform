"""Check application imports without booting workers or opening any database."""
import ast
from graphlib import TopologicalSorter
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def dependencies(path):
    package = path.parent.relative_to(ROOT).parts
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            prefix = package[:len(package)-node.level+1] if node.level else ()
            name = '.'.join((*prefix, node.module or '')).strip('.')
            yield name
            for item in node.names:
                yield name + '.' + item.name


class ModuleBoundaries(unittest.TestCase):
    def test_runtime_import_graph(self):
        paths = list(ROOT.glob('*.py'))
        for package in ROOT.glob('*/__init__.py'):
            if package.parent.name not in ('tests','scripts','deploy'):
                paths.extend(package.parent.rglob('*.py'))
        modules = {'.'.join(p.relative_to(ROOT).with_suffix('').parts).removesuffix('.__init__'):p
                   for p in paths}
        self.assertTrue({'core','core.time_utils','core.http_utils','core.errors','cli'} <= modules.keys())
        graph = {name:set(dependencies(path)) & modules.keys() for name,path in modules.items()}
        for name, deps in graph.items():
            self.assertNotIn('app',deps, name+' must receive its Flask dependencies at registration')
        tuple(TopologicalSorter(graph).static_order())

    def test_account_and_monitoring_imports_do_not_start_flask_or_load_documents(self):
        subprocess.run([sys.executable,'-B','-c',"""
import sys
import account_grants, business_policy, access_policy, work_watch, infinity_archive
assert not {'app','staff.documents','staff.photos','staff.routes'} & sys.modules.keys()
"""],cwd=ROOT,check=True)

    def test_no_self_module_injection(self):
        # Ban even storing a module reference for indirect forwarding later.
        for source in ROOT.rglob('*.py'):
            relative = source.relative_to(ROOT)
            if relative.parts[0] in ('tests','instance','node_modules') or not all(
                    part.isidentifier() for part in relative.parts[:-1]):
                continue
            tree = ast.parse(source.read_bytes(), filename=str(source))
            aliases = {'sys'}
            tables = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    aliases.update(a.asname or a.name for a in node.names if a.name == 'sys')
                if isinstance(node, ast.ImportFrom) and node.module == 'sys':
                    tables.update(a.asname or a.name for a in node.names if a.name == 'modules')
            for node in ast.walk(tree):
                if not isinstance(node, ast.Subscript) or not isinstance(node.slice, ast.Name):
                    continue
                table = node.value
                registry = (isinstance(table, ast.Name) and table.id in tables) or (
                    isinstance(table, ast.Attribute) and table.attr == 'modules'
                    and isinstance(table.value, ast.Name) and table.value.id in aliases)
                self.assertFalse(registry and node.slice.id == '__name__', f'{relative}:{node.lineno}')

    def test_library_imports_are_inert(self):
        subprocess.run([sys.executable, '-B', '-c', """
import importlib, pkgutil, sys, sqlite3, threading
from unittest.mock import patch
from contextlib import ExitStack
def forbidden(*args, **kwargs):
    raise AssertionError('Unexpected startup during library import')
with ExitStack() as stack:
    for target in (threading.Thread, sqlite3):
        stack.enter_context(patch.object(target, 'connect' if target is sqlite3 else 'start', forbidden))
    try:
        import psycopg2
    except ImportError:
        pass
    else:
        stack.enter_context(patch.object(psycopg2, 'connect', forbidden))
    for name in ('core','reports','database','auth'):
        package = importlib.import_module(name)
        for item in pkgutil.walk_packages(package.__path__, name+'.'):
            importlib.import_module(item.name)
    import cli
    assert 'app' not in sys.modules
"""], cwd=ROOT, check=True, timeout=30)

    def test_staff_table_ownership(self):
        for source in ROOT.glob('*.py'):
            self.assertNotRegex(source.read_text(),
                r'(?i)\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+staff_(?:bindings|profiles|requests|documents|document_log)\b',
                f'{source.name} must use staff interfaces')


if __name__ == '__main__':
    unittest.main()
