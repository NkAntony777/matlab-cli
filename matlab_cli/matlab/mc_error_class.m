function c = mc_error_class(err)
% mc_error_class —— 把 MATLAB 异常分类，供 Python 侧翻译成稳定错误码。
%   'output_type_unsupported' -> OUTPUT_TYPE_UNSUPPORTED（退出码 4）
%   'input_type_unsupported'  -> INPUT_TYPE_UNSUPPORTED（退出码 3）
%   'runtime'                 -> RUNTIME_ERROR（退出码 1）
    id = '';
    try
        id = err.identifier;
    catch
        id = '';
    end
    if startsWith(id, 'mc:unsupported')
        c = 'output_type_unsupported';
    elseif startsWith(id, 'mc:input_unsupported')
        % 只有**本 CLI 自己的解码器**抛的才算"输入类型不受支持"；
        % 用户函数里的普通错误（哪怕 identifier 恰好叫 mc:input）仍算运行期错误。
        c = 'input_type_unsupported';
    else
        c = 'runtime';
    end
end
