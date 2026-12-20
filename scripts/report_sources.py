"""Read audit candidates without importing the server or running installers."""
import ast
from pathlib import Path


def report_nodes():
    # Report helpers take precedence over compatibility aliases in app.py.
    for module in ('reports/routes.py', 'mailer/config.py', 'voice/infinity.py', 'voice/callbacks.py'):
        routes = ast.parse(Path(module).read_bytes())
        install = next(n for n in routes.body if isinstance(n, ast.FunctionDef) and n.name == 'install')
        yield from (n for n in install.body if isinstance(n, ast.FunctionDef))
    yield from ast.parse(Path('app.py').read_bytes()).body
