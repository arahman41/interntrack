Do the following end-of-session wrap-up for InternTrack:

1. Review what we worked on this session
2. Update CLAUDE.md:
   - Move fixed bugs out of "Active bugs" section
   - Add any new bugs found
   - Add any new conventions we established
   - Update current phase if it changed
   - Add a "Last session" line with today's date and 
     one sentence summary of what was done
3. Stage and commit: git add CLAUDE.md && git commit -m "chore: update CLAUDE.md [date]"
4. Print a summary of what was updated
```

Then at the end of any Claude Code session, just type:
```
/wrap-up
```

And it runs the whole protocol automatically.

---

## How to trigger it without the slash command

If you forget or just want to do it inline, say this at the end of any session:
```
Before we finish, update CLAUDE.md to reflect what we did 
today and commit it.