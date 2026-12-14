# mygo · An LLM-based Go tutor

[简体中文](README.md) | **English**

mygo helps beginners learn the board game Go through personalized study plans, interactive lessons, guided practice, and game reviews. The tutor uses actual board positions and the learner’s previous answers to organize lessons, explain moves, and choose follow-up exercises.

**Selecting a model for teaching** starts with checking how well it understands Go. A tutor needs to read the board accurately, follow a sequence of moves, and adapt its explanations to the learner. mygo includes **Go Bench** and **LLM matches** to help developers compare candidate models before evaluating their teaching.

[Quick start](#quick-start) · [Teaching](#teaching) · [Model selection](#model-selection) · [Go Bench](#go-bench) · [LLM matches](#llm-matches) · [API reference](docs/board-and-api.md) · [MIT license](LICENSE)

## Teaching

| Component | Role | Implementation |
| --- | --- | --- |
| Head coach | Selects lessons and problem sets based on goals, course progress, and practice history. Conversations share the current study plan. | [Study planner](llmboard/coach_planning.py) |
| Course author | Develops outlines, board positions, and interactive lesson pages from learning objectives and prerequisites. Validated courses are published as versioned releases. Drafts that fail validation remain available for review. | [Course generation](llmboard/course_author.py) · [Validation](llmboard/course_store.py) |
| Practice coach | Offers progressive hints based on the position and the learner’s attempts. Records hint use and retries. | [Teaching skills](skills/) · [Learning records](llmboard/learning_store.py) |

### Verifying board positions

The language model organizes the lesson and explains the reasoning behind moves. The [Go rules engine](llmboard/game.py) checks move legality, connected groups, liberties, and captures. It also replays the variations used in lessons. An optional KataGo integration supports game review and analysis of candidate moves. Human review remains important for judging strategic explanations and teaching quality.

### Assessing progress

mygo distinguishes first-attempt success, success after a hint, success after a retry, and skipped problems. Under the [default course assessment rule](llmboard/learning_store.py), a learner must independently solve regular checks involving at least two distinct stone patterns and also solve an unfamiliar problem that tests the same concept. This measures progress on individual concepts. It does not assign a Go rank.

The [Go knowledge graph](go-knowledge/README.md) links terms, concepts, prerequisites, and learning objectives. The public dataset includes 119 concepts, 326 terminology entries, and eight learning stages.

## Model selection

Course authors need to produce accurate positions and variations. A tutor working with a learner also needs to follow the learner’s moves, identify where their reasoning went wrong, and decide how much help to give.

| Evaluation | Question | Evidence to compare |
| --- | --- | --- |
| [Go Bench](#go-bench) | Can the model read a given position and choose a legal, correct move? | Accuracy by problem type, illegal moves, formatting errors, and unanswered questions |
| [LLM matches](#llm-matches) | Can the model track a changing position and respond coherently to its opponent? | Game results, SGF records, critical moves, and subsequent variations, optionally reviewed with KataGo |
| Teaching review | Can the model explain variations, identify misconceptions, and offer appropriate hints? | Human review of lessons, explanations, and feedback produced for the same learning objectives and learner history |

For comparable results, keep the benchmark version, board size, and tool permissions fixed. Record model versions, reasoning settings, and match conditions. Play multiple games and alternate colors. Use problem accuracy and match outcomes alongside a review of actual teaching tasks when choosing a model.

### Go Bench

[Go Bench](http://127.0.0.1:8765/ai#bench) evaluates models on a fixed set of problems. Each question presents a position independently. The grader checks move legality and compares the first move with the accepted answers. Reports group results by problem type and distinguish correct moves, legal mistakes, illegal moves, invalid output, and missing answers.

The workbench can query a model API directly or export questions for an external agent. Custom benchmarks use a content fingerprint to identify the version used in each evaluation. The six included problems are enough to verify the evaluation workflow. A broader sample is needed to estimate playing strength.

```bash
# Export questions without the reference answers
python board.py ai bench questions --out questions.json

# Grade a JSON object mapping problem IDs to move coordinates
python board.py ai bench grade answers.json --out report.json

# Run an evaluation directly after configuring a model API key
python board.py ai bench run --out model-report.json
```

Question export and offline grading work without the web server. See [go-starter.json](benchmarks/go-starter.json) for the dataset format and [go_bench.py](llmboard/go_bench.py) for the scoring implementation.

### LLM matches

In the [match workspace](http://127.0.0.1:8765/ai#match), configure Black and White separately on a 9×9, 13×13, or 19×19 board. A model can play another model, a human, KataGo, or an external agent. The server supports concurrent games. Export games as SGF files or review them move by move under **我的棋谱** (My games).

External agents can read the position, wait for their turn, and submit moves through the command line or HTTP API. Including the position version with a move prevents the server from accepting a decision made on an outdated board.

With the local server running and `DEEPSEEK_API_KEY` set, run up to six moves of model self-play on a 9×9 board in a second terminal.

```bash
python board.py ai duel --size 9 --plies 6
```

## Quick start

Use Python 3.12 to run the web app. The starter problems, local board, and SGF viewer work without a model API key.

```bash
git clone https://github.com/vladilena8686/mygo.git
cd mygo
python serve.py --host 127.0.0.1 --open
```

Open the [coach workspace](http://127.0.0.1:8765/ai#coach) or go straight to [practice](http://127.0.0.1:8765/ai#practice). The server uses port 8765. Press Ctrl+C to stop it. Keep `--host 127.0.0.1` for local use. Omitting `--host` makes the server listen on all network interfaces.

The application interface is in Simplified Chinese. To use the AI coach or generate courses, configure a model under **设置 → 模型提供商** (Settings → Model providers).

## What the repository includes

- **Teaching materials** — The repository includes [six starter problems on a 9×9 board](benchmarks/go-starter.json) and six replayable teaching examples in the knowledge graph. Third-party graded problem collections, personal learning records, and third-party background artwork are excluded.
- **Models and data** — Cloud providers receive the conversation, problem, or game context needed for each request and may charge for usage. The app stores API keys entered through the interface in plain text in `.llmboard/ai-providers.json`. Keep that directory private.
- **Advanced analysis** — Supply your own KataGo executable and model weights. Copy `llmboard.example.json` to `llmboard.json`, set the paths, and enable the engine.
- **Windows desktop app** — Run `python build_desktop.py`, then double-click `start_gui.bat`. Use a fresh clone for distribution builds to avoid bundling local files.

## Development and validation

The [board and API reference](docs/board-and-api.md) covers SGF, the command line, HTTP endpoints, multi-model matches, and Go Bench. The reference and the [QA guide](qa/README.md) are in Chinese.

```bash
python -m unittest test_board test_ai_go test_go_knowledge test_knowledge_graph_agent
python go-knowledge/scripts/validate_graph.py
python go-knowledge/scripts/validate_curriculum.py
```

mygo is available under the [MIT license](LICENSE).
