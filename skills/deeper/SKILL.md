---
name: deeper
description: "Ask for a deeper version of a project, repo, folder or system, not a bigger one: read its own docs, confirm its job with the user, then answer four questions (what a top professional in the field would do that the user is not asking for, the rawest material to start from, the methods and tools, and what outside evidence would show the result is right) and rewrite it into the prompt a session should get to do exactly that. Read-only. Use when the user says '/deeper <subject>', 'go deeper on X', 'a deeper version of X', or '/deeper' with no subject (then ask what to go deeper on)."
---

# /deeper: a deeper version of a subject, not a bigger one

Inspired by Felix Rieseberg's essay [How to be more ambitious: A tutorial for humans with models](https://felixrieseberg.com/how-to-be-more-ambitious-a-tutorial-for-humans-with-models): its depth axis (deeper, not bigger) and its outside judge (do not let the model grade itself) are this skill's core.

The prompt text in Step 3 is the user's own wording, generalized to any subject: keep it word for
word. Only the bracketed slots change.

If `skills.local_dir` from `python3 $SESSION_NOTES/bin/notes_config.py` is non-empty and
`<skills.local_dir>/deeper.md` exists, read it after this file: it is the user's own addendum and
wins on conflict.

**Read-only for the whole skill.** Do not build, file, commit or change anything, including
memory, ledgers and tracked items. The output is an answer and a prompt, nothing else.

## Step 0: the subject

The subject is `$ARGUMENTS`: a project, repo, folder or system (`/deeper my-service`,
`/deeper the inbox skill`). With no argument and no subject named in the user's message, ask one
question, "What should I go deeper on?", and wait for the answer.

## Step 1: find and read its own docs

Locate the subject on this machine (its folder, repo, skill directory or scope) and read, in
this order, whichever exist:

- its README
- its design docs (for example `docs/design.md`, a design or architecture page, a SKILL.md)
- its current plan or RESUME entry (a plan file in the repo, or the scope's RESUME line)

Name the files you read, by path, in your reply. If one of the three kinds does not exist, say
so; do not substitute a guess for it.

## Step 2: confirm the job with the user

From those docs, state the subject's job in one sentence, then ask the user to confirm or correct
it, and wait. Their view of the job is the anchor for everything after it: never invent it, and
never go on to Step 3 with a job sentence they have not confirmed.

In the same reply, state the subject's field (for a session-memory toolkit it might be
"developer tools, agent infrastructure"), inferred from the docs, so they can correct that too.

## Step 3: run the prompt

With the job confirmed, answer this prompt as if the user had typed it, the slots filled in:

> I want a deeper version of [subject], not a bigger one. As I see it, its job is [the job
> sentence the user confirmed in Step 2]. Read [the files named in Step 1] first.
>
> Before proposing anything:
> 1. Say what a top professional in this field ([the subject's field, as stated in Step 2, with the user's correction if they gave one]) would do here that I'm not asking for.
> 2. Name the rawest material they would start from, instead of what has already been digested for me. Point at where it lives on this machine.
> 3. Name the specific methods and tools they would use.
> 4. Say what, other than you or me, would show the result is right.
>
> Then rewrite this into the prompt I should give a session to do exactly that. Read-only for now: don't build, file or change anything.

For item 2, point at real paths: check that each one exists before naming it. End with the
rewritten prompt in a fenced block, ready to paste into a new session.

## Step 4: offer a second, independent answer

Close with exactly one yes/no question: offer to have a second model answer the same prompt
independently (a fresh sub-agent with the model and effort that
`python3 $SESSION_NOTES/bin/notes_config.py --model reviewer_large` prints, set on the sub-agent
call, run in this session on the user's plan), and merge both answers into one spec.

Never run it on your own: a second full answer takes time and a share of the plan's usage, so it
runs only on the user's yes to that question. On a yes, give the
second model fresh context: the filled-in Step 3 prompt and the paths from Step 1, not your
answer. Then merge the two answers into one spec, marking where they agree and where they
differ, and end with the merged rewritten prompt. Still read-only.
