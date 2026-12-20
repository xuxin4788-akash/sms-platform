"""Read audit candidates without importing the server or running installers."""
import ast
from pathlib import Path


def shared_nodes():
    """Expose extracted definitions to offline audits without running factories."""
    for module in ('auth/routes.py', 'auth/scope.py', 'contacts/normalization.py',
                   'settings/limits.py', 'settings/prices.py', 'database/runtime.py', 'reports/pricing.py', 'reports/cache.py'):
        tree = ast.parse(Path(module).read_bytes())
        install = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'install')
        for node in install.body:
            if isinstance(node, ast.FunctionDef) or (isinstance(node, ast.Assign)
                    and isinstance(node.value, (ast.Constant, ast.Dict, ast.Tuple, ast.BinOp))):
                yield node
    yield from ast.parse(Path('app.py').read_bytes()).body


def report_nodes():
    # Report helpers take precedence over compatibility aliases in app.py.
    for module in ('reports/routes.py', 'mailer/config.py', 'voice/infinity.py', 'voice/callbacks.py'):
        routes = ast.parse(Path(module).read_bytes())
        install = next(n for n in routes.body if isinstance(n, ast.FunctionDef) and n.name == 'install')
        yield from (n for n in install.body if isinstance(n, ast.FunctionDef))
    yield from shared_nodes()
