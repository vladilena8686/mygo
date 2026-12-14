# 正反例

## 正例: 一页一个目标, 素材可核对

```json
{
  "slide_id": "slide-04",
  "type": "demonstration",
  "title": "填上最后一口气",
  "concept_ids": ["capture", "liberties"],
  "board_ref": "board-atari-01",
  "narration": "看清楚: 白棋下在 D5, 黑棋最后一口气被填掉, 这块黑棋当场被提。",
  "steps": [
    {"id": "step-01", "action": "mark_liberties", "target_ref": "D6"},
    {"id": "step-02", "action": "play_variation", "target_ref": "variation-fill-last"}
  ],
  "completion": {"kind": "viewed_steps", "step_ids": ["step-01", "step-02"]}
}
```

要点: 目标只有一个 (看懂提子过程); 素材是真实素材 id; 动作在白名单内;
讲解说清"看什么", 不直接给练习题的答案。

## 反例: 讲解里泄题

```json
{
  "slide_id": "slide-06",
  "type": "exercise",
  "narration": "黑棋在 F4, 它最后一口气在 F3, 答案就是 F3。",
  "teacher": {"answer": "F3"}
}
```

问题: 练习页的讲解直接写出了答案, 学生不用想。改成"黑棋在 F4, 只有一口气, 先找出它在哪"。

## 反例: 事实与棋盘不符

```json
{
  "slide_id": "slide-03",
  "board_ref": "board-two-libs-01",
  "facts": {"target": "D6", "liberty_count": 1}
}
```

问题: 这块棋其实有两口气。课件里的气数必须来自实际棋盘, 写错会让整个教学链失真。
服务端会按棋盘改正并记一条 warning。

## 反例: 一页塞两个知识点

```json
{
  "slide_id": "slide-07",
  "title": "角上的气与打吃",
  "concept_ids": ["liberties", "atari", "capture", "sente"]
}
```

问题: 一页四个知识点, 学生记不住, 也没法判断自己学会了没有。
拆成两页, 一页只讲一个动作。
