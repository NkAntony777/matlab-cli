classdef demo_thing
    % demo_thing —— 类方法示例：演示 classdef 的方法怎么进能力目录。
    properties
        Value
    end
    methods
        function obj = demo_thing(v)
            % demo_thing —— 构造器：造一个 demo_thing 对象。
            obj.Value = v;
        end
        function out = scaled(obj, k)
            % scaled —— 把 Value 乘以 k。
            out = obj.Value * k;
        end
    end
    methods (Static)
        function out = make(v)
            % make —— 静态方法：不依赖对象。
            out = v;
        end
    end
end
