# Auto mode

```toml
[ship]
mode = "auto"
deploy = "ssh shop 'cd /srv/shop && ./deploy.sh $NIGHTWATCHMAN_SHA'"
watch_hours = 24
```

With this, a fix that passed every check and the review is pushed to your main branch and deployed. Then the log is
watched for `watch_hours`. Errors in the first `grace_s` seconds do not count, because they may come from the restart. If the same error comes back, that one commit is reverted, the revert is deployed, and you are told.

Start with pull requests. Switch when you have merged a few of its fixes without changing them, and when these are true:

- **You would merge on green yourself.** The checks are your tests plus a reader. A bug your suite cannot see goes live.
- **Your deploy is one command that can be repeated.** It gets the commit in `NIGHTWATCHMAN_SHA` and a checked-out copy in
  `NIGHTWATCHMAN_REPO`. It must exit with an error when the new version does not come up. If a push to main deploys by itself,
  leave `deploy` empty and set `grace_s` to more than that takes; otherwise the old version's errors undo a good fix.
- **Going back is only going back to older code.** Undo reverts a commit. It cannot bring back data or undo a message. Keep migrations
  and anything that sends or pays out of `editable`, or list them in `protected`.
- **Everything on main may go live.** A fix or an undo deploys the main branch as it is, with whatever others have merged since
  your last deploy. If main holds work that is not released on purpose, stay with pull requests.
- **You read what it tells you.** Set `notify.command`.

## What still waits for you

- A fix made while some tests were already failing on main, or where a test failed once and then passed. Green proves less
  then, so it becomes a pull request.
- An error that came back. It is undone and not tried again.
- A deploy that failed, or a push that was refused five times.

The review cannot be turned off here. The checks prove that a test failed before and passes now. They do not prove that the test
is about *this* error; only the reviewer asks that.

## If main moves

The commit that ships is the one that was checked. When someone pushed in the meantime, the fix is moved onto the new main,
must still be the same change, and goes through every check again there. Only the review is not repeated.

## Undo by hand

```bash
nightwatchman pause
nightwatchman show 12        # has the commit that was shipped
git revert <commit>
```

Then deploy the way you always do.
