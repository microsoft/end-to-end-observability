"""Generated package startup anchor; capture before application imports."""
# Content manifest: bebdfbdf1a29085a7d54ea9a6eb4fc3a64bfc1e41093402c4bf742ddd0ca631e
import importlib.util as _itops_util
import os as _itops_os
import sys as _itops_sys
_itops_name = __name__ + '.release_identity'
if _itops_name not in _itops_sys.modules:
    _itops_file = _itops_os.path.join(_itops_os.path.dirname(__file__), 'release_identity.py')
    _itops_spec = _itops_util.spec_from_file_location(_itops_name, _itops_file)
    _itops_module = _itops_util.module_from_spec(_itops_spec)
    _itops_sys.modules[_itops_name] = _itops_module
    with open(_itops_file, 'rb') as _itops_stream:
        exec(compile(_itops_stream.read(), _itops_file, 'exec', dont_inherit=True), _itops_module.__dict__)
globals()['release_identity'] = _itops_sys.modules[_itops_name]
_itops_sys.modules[_itops_name].bootstrap_package(__file__, service='worker')
from ._release_package_init import *
from ._release_package_init import __all__, __version__
