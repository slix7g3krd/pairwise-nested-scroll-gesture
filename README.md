# pairwise-nested-scroll-gesture

## 领域

应用开发

## 主题

嵌套滚动主轴锁定与事件交还

## 说明

手势按主轴锁定、边界按事件交还、点击按惯性中断。

## 目录

- `mobile/__init__.py`
- `mobile/nestscroll.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_nestscroll.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
