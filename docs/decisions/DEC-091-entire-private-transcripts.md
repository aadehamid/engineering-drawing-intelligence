# DEC-091: Entire records agent sessions here again, and their transcripts go to a private repository

Status: Decided
Date: 2026-12-26

## Context

Entire links each commit to the agent session that made it, and uploads the
transcript on `git push`. By default the transcript goes to the repository that
holds the code. This repository is public, so its 17 earlier transcripts are
public too. Entire's Git hooks were also missing from `scripts/hooks`, the
folder Git reads here, so new commits got no transcript.

## Decision

1. **New transcripts go to a private repository.** The tracked
   `.entire/settings.json` names `aadehamid/entire-transcripts`, which holds the
   transcripts of all the owner's projects.
2. **Entire's Git hooks are tracked in `scripts/hooks`.** The project's
   check still runs before the code is pushed, and a failed check stops the push.
3. **Entire uploads the transcript first, then the check runs.** The check is
   in `scripts/hooks/pre-push.pre-entire`, which Entire's `pre-push` starts
   after the upload. So the transcript goes to the private repository even when
   the check then stops the push. The agent had first recommended running the
   check first. It changed that recommendation because Entire replaces
   `scripts/hooks/pre-push` whole when its hooks are refreshed, which would
   remove a check written there.

The 17 public transcripts stay where they are. Copies are in the private
repository. Removing the public ones needs a separate decision.

## Alternatives considered

- One private repository per project: more to maintain, with no benefit found
  for a single owner.
- Uploads turned off: Entire's website could not show the transcripts.
- The check written into `scripts/hooks/pre-push` itself: Entire replaces that
  file whole when its hooks are refreshed, which removes the check.

## Owner's words

On 2026-12-26 the agent asked (code marks removed from the names):

> Do you want me to create the private GitHub repository
> aadehamid/entire-transcripts, connect it to your Entire account, and send
> future transcripts there from enterprise-people-graph first, then from
> engineering-drawing-intelligence, enterprise-context-engineering and
> personal-agent-skills if that works?

The owner answered:

> lets do it

The agent then recommended "adding the hooks in the same pull request as the
setting, and keeping that project's own check first", and asked:

> Do you want me to copy those 57 older transcripts into
> aadehamid/entire-transcripts, and add Entire's Git hooks to
> engineering-drawing-intelligence?

The owner answered:

> yes go ahead

On the order, the agent asked:

> Are you okay with Entire uploading the transcript to your private repository
> before the check runs in engineering-drawing-intelligence, so I can open its
> pull request? A failed check still stops the code from being pushed.

The owner answered:

> yes upload to my private repo..

## Evidence

- `gh repo view aadehamid/entire-transcripts --json visibility` printed
  `PRIVATE` on 2026-12-26.
- `git ls-remote` showed the 17 transcripts in the private repository on the
  same day, with the author's address replaced by the GitHub no-reply address.
