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

    def test_staff_table_ownership(self):
        for source in ROOT.glob('*.py'):
            self.assertNotRegex(source.read_text(),
                r'(?i)\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+staff_(?:bindings|profiles|requests|documents|document_log)\b',
                f'{source.name} must use staff interfaces')


if __name__ == '__main__':
    unittest.main()
