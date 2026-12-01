import matlab.engine as e
eng = e.start_matlab()
try:
    eng.feval('matlab.engine.shareEngine', nargout=0)
    print('SHARE OK (nargout=0)')
    names = list(e.find_matlab())
    print('FIND:', names)
except Exception as ex:
    print('SHARE ERR:', type(ex).__name__, str(ex)[:400])
try:
    eng.exit()
except Exception:
    pass