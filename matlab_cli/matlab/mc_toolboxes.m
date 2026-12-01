function mc_toolboxes(outFile)
% mc_toolboxes —— 探测已装产品/工具箱与许可可用性，写成 UTF-8 JSON。
%
% 成功输出：
%   {ok:true, toolboxes:[{name,version,release,license_feature,
%                         license_available,license_note}],
%             probe_warnings:[...]}
% 失败输出：
%   {ok:false, identifier, message}
%
% 纪律：探测失败**绝不**写成空数组——空数组正是"恒空"病灶（P1-1）；
% 调用方必须显式标注"探测不可用"并点名原因。
%
% 数据来源（都是 MATLAB 真实 API，无写死清单）：
%   ver                   —— 已装产品名/版本/release
%   license(test, feature) —— 许可可用性（特征名 = 产品名或下划线形式）
%
% 性能口径：整次探测 ~0.1 s（ver 0.098 + license 每次 ~0.002）。
% **刻意不用** matlab.addons.installedAddons：它首次调用要 ~2.9 s
% （加载项框架初始化），而冷路径（matlab -batch）每次调用都要付这笔钱
% ⇒ 实测会把冷路径从 ~15.3 s 推到 ~18.3 s，撞穿性能护栏。
% Enabled 信号是nice-to-have，不是"装没装/能不能用"的必要条件。
    try
        warns = {};
        v = ver;
        n = numel(v);
        boxes = struct('name', {}, 'version', {}, 'release', {}, ...
                       'license_feature', {}, 'license_available', {}, ...
                       'license_note', {});
        for k = 1:n
            nm = char(v(k).Name);
            boxes(k).name = nm;
            boxes(k).version = char(v(k).Version);
            boxes(k).release = char(v(k).Release);
            % 许可特征名候选：产品名本身 / 空格换下划线（MathWorks 惯用约定）
            cands = {nm, strrep(nm, ' ', '_')};
            if strcmp(cands{1}, cands{2})
                cands = cands(1);
            end
            feat = cands{1};
            lavail = false;
            for c = 1:numel(cands)
                try
                    r = license('test', cands{c});
                catch
                    r = 0;
                    warns{end + 1} = sprintf('license(test,%s) 抛错', cands{c});
                end
                if r == 1
                    feat = cands{c};
                    lavail = true;
                    break;
                end
            end
            boxes(k).license_feature = feat;
            boxes(k).license_available = lavail;
            note = '';
            if ~lavail
                % 不猜：要么真没许可，要么该产品的许可特征名不在候选内
                note = sprintf(['license(test) 对候选特征名均返回 0：' ...
                                '许可不可用，或该产品的许可特征名不在候选内' ...
                                '（已试 %s，未确认）'], feat);
            end
            boxes(k).license_note = note;
        end
        payload = struct('ok', true, 'toolboxes', boxes, ...
                         'probe_warnings', {warns});
        mc_write_utf8(outFile, jsonencode(payload));
    catch err
        mc_write_utf8(outFile, jsonencode(struct('ok', false, ...
            'identifier', err.identifier, 'message', err.message)));
    end
end