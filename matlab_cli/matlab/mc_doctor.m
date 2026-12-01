function mc_doctor(outFile)
% mc_doctor —— 采集 MATLAB 环境信息并写成 UTF-8 JSON（供 doctor 命令用）。
    try
        info = struct();
        info.version = string(version);
        info.release = string(version('-release'));
        info.license_matlab = double(license('test', 'MATLAB'));
        info.root = string(matlabroot);
        info.computer = string(computer);
        info.arch = string(computer('arch'));
        info.pwd = string(pwd);
        % 工具箱与许可探测（P1-1）：统一走 mc_toolboxes。
        % 探测失败**绝不**写空数组（空数组正是"恒空"病灶）——
        % 留 toolboxes_error，让 Python 侧显式标注"探测不可用"并点名原因。
        try
            tb_file = fullfile(tempdir, ...
                sprintf('mc_toolboxes_%d.json', feature('getpid')));
            mc_toolboxes(tb_file);
            tb = jsondecode(mc_read_utf8(tb_file));
            delete(tb_file);
            if tb.ok
                info.toolboxes = tb.toolboxes;
                if ~isempty(tb.probe_warnings)
                    info.toolbox_probe_warnings = tb.probe_warnings;
                end
            else
                info.toolboxes_error = sprintf('MATLAB 侧探测失败：%s: %s', ...
                    char(tb.identifier), char(tb.message));
            end
        catch terr
            info.toolboxes_error = sprintf('MATLAB 侧探测异常：%s', terr.message);
        end
        info.ok = true;
        mc_write_utf8(outFile, jsonencode(info));
    catch err
        mc_write_utf8(outFile, jsonencode(struct('ok', false, ...
            'identifier', err.identifier, 'message', err.message)));
    end
end
