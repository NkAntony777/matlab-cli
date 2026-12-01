function mc_exec(codeFile, outFile, cwd, setFile, capture)
% mc_exec —— **通用入口**：在 MATLAB 基础工作区里跑任意代码，并可读写工作区变量。
%   codeFile : 含待执行代码的 .m 文件（内容就是代码本身，不是函数）
%   outFile  : UTF-8 JSON 结果文件
%   cwd      : 工作目录（可选）
%   setFile  : UTF-8 JSON，{"变量名": 值, ...}，**先**写入工作区再执行（可选）
%
% 产出：
%   ok        布尔
%   value     最后一条表达式的值（若有）
%   console   控制台输出
%   workspace 捕获到的基础工作区变量 [{name, class, value}, ...]
%   diagnostics 降级诊断
%
% 为什么单独一个入口：这样"任意代码/任意函数/任意脚本 + 工作区变量"都能覆盖，
% **不需要为每个函数加命令**。
    if nargin < 4, setFile = ''; end
    if nargin < 5, capture = 1; end
    try
        if ~isempty(strtrim(cwd))
            cd(cwd);
        end
        if ~isempty(strtrim(setFile))
            sets = mc_decode(mc_read_utf8(setFile));
            if isstruct(sets) && isscalar(sets)
                names = fieldnames(sets);
                for k = 1:numel(names)
                    assignin('base', names{k}, sets.(names{k}));
                end
            end
        end
        code = mc_read_utf8(codeFile);
        % **最后一条表达式的值**（契约 §9.1 承诺 output.value 就是它）：
        % 执行前先清掉旧的 ans（否则会拿到上一次调用的残留），
        % 执行后取 ans —— 代码以分号结尾/没有输出时 ans 不存在 ⇒ 值为空。
        try
            evalin('base', 'clear ans');
        catch
        end
        consoleOut = evalc('lastErr = []; try; evalin(''base'', code); catch e; lastErr = e; end;');
        res = struct();
        res.ok = true;
        res.value = [];
        res.console = string(consoleOut);
        res.diagnostics = cell(0, 0);
        hasAns = false;
        try
            lastVal = evalin('base', 'ans');   % 没有表达式结果 ⇒ 取不到
            hasAns = true;
        catch
            lastVal = [];
        end
        if hasAns
            % ⚠️ 类型**不受支持**时让它抛出去（⇒ OUTPUT_TYPE_UNSUPPORTED，
            % 退出码 4）——绝不静默把值丢掉。partial 走 diag 留痕。
            [payload, diag] = mc_encode(lastVal);
            res.value = payload;
            if ~isempty(diag)
                res.diagnostics = diag;
            end
        end
        if capture
            res.workspace = mc_capture_workspace();
        end
        res.code_error = mc_code_error(lastErr);
        mc_write_utf8(outFile, jsonencode(res));
    catch err
        mc_write_utf8(outFile, jsonencode(mc_error_payload(err)));
    end
end
