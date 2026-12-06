# Prompt tests

Melody's chat prompt (`CHAT_SYSTEM` in `melody/agent.py`) is long. These tests talk to the real chat and check
that each rule still changes what Melody does. They catch a prompt edit that breaks behavior, and they show
which rules can go.

- `cases.json`: each case names the prompt rules it guards (a piece of the rule's text), what to say, and what
  the reply must do: tools called or not called, text it must or must not contain, choice buttons, length.
  Every reply also gets global checks: no tool names, no JSON, no question left in the text when buttons are
  shown, and no "current strategy".
- `run.py`: runs the cases on a throwaway copy of the workspace, so cases that create strategies change nothing
  real. Each turn costs about $0.003, and the spend counts toward the daily cap. Results go to `results/`.

## Commands

```bash
python prompt_tests/run.py                        # every case (about $0.06)
python prompt_tests/run.py --case help            # one case
python prompt_tests/run.py --rule "vocabulary"    # the cases guarding rules with that text
python prompt_tests/run.py --coverage             # which rules no case guards (free)
python prompt_tests/run.py --repeat 3             # run each case 3 times, pass on a majority
```

## Is a rule needed?

1. Run `--coverage`. A rule no case guards is untested: write a case for it, or consider removing it.
2. Drop the rule and run the cases that guard it:
   `python prompt_tests/run.py --drop "Never name a tool" --rule "Never name a tool" --repeat 3`
3. If they still pass, the behavior holds without the rule, so remove it. If they fail, keep it.

## After changing the prompt

Run the whole suite. When you rename a rule's text, update the `rules` pieces in `cases.json`. `--coverage`
prints STALE for any piece that no longer matches a rule.

The model is not deterministic. Treat one failure as a hint, and confirm it with `--repeat 3`.
