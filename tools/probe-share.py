import os

import matlab.engine as e
eng = e.start_matlab()
try:
    print('WHICH:', repr(eng.feval('which', 'matlab.engine.shareEngine', nargout=1)))
except Exception as ex:
    print('WHICH ERR:', ex)
try:
    r = eng.feval('matlab.engine.shareEngine', nargout=1)
    print('SHARE OK:', repr(r))
    print('FIND:', list(e.find_matlab()))
except Exception as ex:
    print('SHARE ERR:', type(ex).__name__, str(ex)[:400])
try:
    root = eng.feval('matlabroot', nout=1)
    eng.addpath(os.path.join(root, 'toolbox', 'matlab',
                            'external', 'engines', 'engine_api'))
    print('ADDPATH OK')
    print('WHICH2:', repr(eng.feval('which', 'matlab.engine.shareEngine', nargout=1)))
    r2 = eng.feval('matlab.engine.shareEngine', nargout=1)
    print('SHARE2 OK:', repr(r2))
    print('FIND2:', list(e.find_matlab()))
except Exception as ex:
    print('SHARE2 ERR:', type(ex).__name__, str(ex)[:400])
try:
    eng.exit()
except Exception:
    pass