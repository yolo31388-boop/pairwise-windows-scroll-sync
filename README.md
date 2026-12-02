# pairwise-windows-scroll-sync

## 领域

应用开发

## 主题

多窗口滚动同步

## 说明

同步按段落锚点、编辑按位置保持、关闭按订阅解绑。

## 目录

- `desktop/__init__.py`
- `desktop/scrollsync.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_scrollsync.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
