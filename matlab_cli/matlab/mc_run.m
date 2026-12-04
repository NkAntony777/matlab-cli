function mc_run(fnName, argsFile, outFile, cwd, capture, nOut)
% mc_run —— 调用一个 .m 函数（按签名传参），写 UTF-8 JSON 结果。
%   fnName   : 目标 .m 函数名
%   argsFile : UTF-8 JSON 文件，内容是 {"参数名": 值, ...}
%   outFile  : UTF-8 JSON 结果文件
%   cwd      : MATLAB 工作目录（可选；为空则不切换）
%   capture  : 是否捕获基础工作区（可选，默认 0）
%   nOut     : 要取几个返回值（可选，默认 1 = 旧行为）
%
% ⚠️ 关键纪律：**绝不能用 struct('f', v) 构造输出信封**。
%    MATLAB 的 struct() 遇到 cell 值会**静默变成结构体数组**，
%    jsonencode 于是输出 JSON **数组**而不是对象（实测踩过：
%    返回 cell 的函数会让整个信封变成数组，Python 侧直接 INTERNAL_ERROR）。
%    一律用**字段赋值**建结构体。
%
% ⚠️ nargout 纪律：以前写死 `out = feval(...)`（永远 nargout=1），于是
%    · 零输出函数**必然**报 MATLAB:TooManyOutputs —— 驱动的问题甩锅给用户函数；
%    · 多输出函数的第 2..N 个返回值**静默消失**且 ok=true（最危险的一种：
%      调用方以为拿全了，其实只拿到第 1 个）。
%    现在按声明的返回值个数驱动 nargout：0 个不取值；N>1 个逐个编码进
%    res.values，任一编码失败整体报错并**点名第几个**（绝不静默丢）。
    if nargin < 4, cwd = ''; end
    if nargin < 5, capture = 0; end
    if nargin < 6, nOut = 1; end
    failedOutput = 0;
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
        nOut = max(0, round(double(nOut)));
        if nOut == 0
            consoleOut = evalc('feval(fnName, vals{:});');
            values = {};
            diag = {};
        elseif nOut == 1
            consoleOut = evalc('out = feval(fnName, vals{:});');
            [enc, diag] = mc_encode(out);
            values = {enc};
        else
            consoleOut = evalc( ...
                'outs = cell(1, nOut); [outs{:}] = feval(fnName, vals{:});');
            values = cell(1, nOut);
            diag = {};
            for k = 1:nOut
                try
                    % mc_encode 每次都从空 diag 起算 ⇒ 必须**累加**，否则第
                    % 1..N-1 个返回值的降级告警（DATETIME_AS_STRING 等）会被
                    % 最后一个覆盖掉，CLI 侧 warnings[] 就少报了。
                    [values{k}, d] = mc_encode(outs{k});
                catch encErr
                    failedOutput = k;
                    mc_rethrow_output_encode(encErr, k, nOut);
                end
                diag = [diag, d];
            end
        end
        res = struct();
        res.ok = true;
        res.nargout = nOut;
        res.value = mc_first_output(values);
        res.values = values;
        res.console = string(consoleOut);
        res.diagnostics = diag;
        if capture
            res.workspace = mc_capture_workspace();
        end
        mc_write_utf8(outFile, jsonencode(res));
    catch err
        extra = struct();
        if failedOutput > 0
            extra.output_index = failedOutput;
        end
        mc_write_utf8(outFile, jsonencode(mc_error_payload(err, extra)));
    end
end

function v = mc_first_output(values)
    if isempty(values)
        v = [];
    else
        v = values{1};
    end
end

function mc_rethrow_output_encode(encErr, k, nOut)
    % 保留原 identifier（决定 error_class -> 稳定错误码），只把"第几个返回值
    % 编码失败"写进消息。identifier 必须是合法 MATLAB 消息标识符，否则退回
    % mc:unsupported —— 绝不因为拼装错误把 OUTPUT_TYPE_UNSUPPORTED 降成
    % RUNTIME_ERROR。
    id = 'mc:unsupported';
    msg = '';
    try
        cand = char(encErr.identifier);
        if ~isempty(regexp(cand, '^[A-Za-z]\w*:[A-Za-z]\w*(:[A-Za-z]\w*)*$', 'once'))
            id = cand;
        end
    catch
    end
    try
        msg = char(encErr.message);
    catch
    end
    error(id, '第 %d 个返回值（共 %d 个）无法编码为 JSON：%s', k, nOut, msg);
end
