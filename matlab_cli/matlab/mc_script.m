function mc_script(scriptFile, outFile, cwd, capture)
% mc_script —— 运行一个 .m 脚本，用 evalc 捕获其控制台输出，再以 UTF-8 JSON 落盘。
%   cwd 为空则不切换工作目录。
    if nargin < 3, cwd = ''; end
    if nargin < 4, capture = 0; end
    try
        if ~isempty(strtrim(cwd))
            cd(cwd);
        end
        % 在**基础工作区**里跑脚本：这样脚本产生的变量能被捕获
        % （直接 run() 会在函数的局部工作区里跑，变量看不见）
        cmd = sprintf('run(''%s'');', strrep(scriptFile, '''', ''''''));
        consoleOut = evalc('evalin(''base'', cmd);');
        res = struct();
        res.ok = true;
        res.value = [];
        res.console = string(consoleOut);
        res.diagnostics = cell(0, 0);
        if capture
            res.workspace = mc_capture_workspace();
        end
        mc_write_utf8(outFile, jsonencode(res));
    catch err
        mc_write_utf8(outFile, jsonencode(mc_error_payload(err)));
    end
end
