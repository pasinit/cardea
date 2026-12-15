# Demo team

The demo shows the team dashboard with recorded, made-up teams in mock mode: it needs no credentials, no kernel and no network beyond your own loopback. It has running, stalled and paused teams.

```
make demo
```

Then open `http://127.0.0.1:8766/`. Nothing you press changes anything; the data is synthetic and holds no personal data or hosts.

| Team | State shown |
| --- | --- |
| running | members working, work moving |
| stalled | a member stuck, with the cause |
| paused | supervisor disabled; Resume shown |
