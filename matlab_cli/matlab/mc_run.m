function mc_run(fnName, argsFile, outFile, cwd, capture)
% mc_run —— 调用一个 .m 函数（按签名传参），写 UTF-8 JSON 结果。
%   fnName   : 目标 .m 函数名
%   argsFile : UTF-8 JSON 文件，内容是 {"参数名": 值, ...}
%   outFile  : UTF-8 JSON 结果文件
%   cwd      : MATLAB 工作目录（可选；为空则不切换）
%
% ⚠️ 关键纪律：**绝不能用 struct('f', v) 构造输出信封**。
%    MATLAB 的 struct() 遇到 cell 值会**静默变成结构体数组**，
%    jsonencode 于是输出 JSON **数组**而不是对象（实测踩过：
%    返回 cell 的函数会让整个信封变成数组，Python 侧直接 INTERNAL_ERROR）。
%    一律用**字段赋值**建结构体。
    if nargin < 4, cwd = ''; end
    if nargin < 5, capture = 0; end
    try
        if ~isempty(strtrim(cwd))
            cd(cwd);
        end
        raw = mc_read_utf8(argsFile);
        args = mc_decode(raw);
        if isstruct(args) && isscalar(args)
            vals = struct2cell(args);
        else
            vals = {args};
        end
        consoleOut = evalc('out = feval(fnName, vals{:});');
        [payload, diag] = mc_encode(out);
        res = struct();
        res.ok = true;
        res.value = payload;
        res.console = string(consoleOut);
        res.diagnostics = diag;
        if capture
            res.workspace = mc_capture_workspace();
        end
        mc_write_utf8(outFile, jsonencode(res));
    catch err
        mc_write_utf8(outFile, jsonencode(mc_error_payload(err)));
    end
end
