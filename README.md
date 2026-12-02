# pairwise-windows-scroll-sync

## 领域

应用开发

## 主题

多窗口滚动同步

## 说明

同步按段落锚点、编辑按位置保持、比例按内容高度、消息按最新覆盖、
关闭按订阅解绑、滚动按单向回环抑制。

## 目录

- `desktop/__init__.py`
- `desktop/scrollsync.py`：15 个入口函数的完整实现
- `tests/test_scrollsync.py`：15 个参数化契约用例
- `tests/test_behaviors.py`：六个缺陷场景的行为测试 + 流水线测试
- `conftest.py`：把仓库根目录加入 `sys.path`

## 六个缺陷与修复

| 缺陷 | 函数 | 修复语义 |
| --- | --- | --- |
| 两侧比例同步找不到对应段落 | `wss_paragraph_anchor` | 滚动位置翻译为 `(段落锚点, 段内偏移)`，对端按自己的版面还原，两侧段落高度不同也能对齐同一段 |
| 编辑后滚动位置跳回顶部 | `wss_keep_on_edit` | 编辑前记住锚点与段内偏移，版面重排后在新版面上还原；锚点段落被删除则落到接替段落 |
| 内容高度不同导致比例定位不齐 | `wss_ratio_by_height` | 先求源侧在自身可滚动范围 `content_height - viewport_height` 上的分位，再乘目标侧自己的范围，并夹紧到合法区间 |
| 快速滚动时节流丢消息、对侧停在中间 | `wss_latest_wins` / `LatestWinsChannel` | 同通道只保留最大 seq，新消息覆盖待发旧消息，过期消息直接丢弃 |
| 关窗后仍发消息并等确认、滚动卡顿 | `wss_unsubscribe` / `SubscriptionRegistry` | 关闭即摘除订阅、扇出目标与该窗口的全部待确认 ack |
| 同步消息双向回环 | `wss_loop_suppress` / `LoopGuard` | origin 标记 + 重入守卫：远端程序化滚动产生的 scroll 事件不回发，守卫在 apply 结束（含异常）后释放 |

其余九个入口构成完整流水线：

- `load_scrollsync`：dict / JSON 字符串 / 文件 / 整数 -> 归一化状态
- `build_scrollsync`：为每对已订阅窗口生成锚点同步计划
- `render_scrollsync`：渲染各窗口视图，滚动位置夹紧到合法范围
- `validate_scrollsync`：校验锚点完整性与滚动范围不变量
- `metrics_scrollsync`：消息数、过期丢弃数、回环抑制数、待确认数等指标
- `audit_scrollsync`：审计发往已关闭窗口的消息、回环回声、seq 断档
- `fallback_scrollsync`：三级降级 锚点 -> 比例 -> 仅本地
- `determinism_scrollsync`：同一状态两遍流水线结果逐字节一致
- `replay_scrollsync`：从检查点重放事件流，重建窗口位置与订阅注册表

所有入口接受纯 dict/list/数字参数，返回 JSON 可序列化结构，无第三方依赖。

## 运行

```bash
python -m pytest -q
```

当前状态：46 个用例全部通过（15 个契约用例 + 31 个行为/流水线用例）。
