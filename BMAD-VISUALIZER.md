# Watching an AI development team work

*Draft: not yet reviewed by the project owner.*

Most of us know what it is like to manage software work we cannot see. You ask how it is going and you hear "fine". With a team of AI agents it is worse: a long pause can mean deep work, a stuck command or nothing at all.

The BMAD Visualizer is a small local dashboard that answers one question: **who is doing what, right now?**

![The dashboard during a real development session](images/dashboard.png)

*Captured from a real session while the project was being finished. The Technical Writer role is working: the card is lit and reads "Running Bash".*

## What you see

- **One card per role.** A working role's card glows and names what it is doing. Idle roles show what they did last.
- **A hub**, the BMAD Orchestrator, for work not done by a particular role.
- **Time and tokens** by role, for the current session.
- **Recent activity**, a running list of what happened and who did it.

It works by listening to Claude Code's hooks. Each time an agent uses a tool, a short note goes to a server on the same machine: which tool, when, which session. The text of your commands and the content of your files are not sent.

## Run it yourself

You need Docker Desktop, Git, Node.js (for the first step), and your own Claude account. The first build downloads a lot and can take a long time.

**1. Get the files**

```bash
git clone -b advanced https://github.com/pstingley/Agentic-SDD-Software-Factory.git
cd Agentic-SDD-Software-Factory
```

**2. Build the base image** (once)

```bash
npx -y @devcontainers/cli build --workspace-folder . --image-name software-specification-base:1.0
```

**3. Build the student image**

```bash
docker build -f Dockerfile.student -t software-specification-advanced:student .
```

**4. Start the container**

```bash
docker run -it --name factory -p 127.0.0.1:8765:8765 software-specification-advanced:student
```

Keep the `127.0.0.1:` in that command. The dashboard has no password, and this keeps it private to your own computer.

**5. Inside the container, make a project, add a BMAD team and start the dashboard**

```bash
mkdir -p ~/project && cd ~/project
bmad-method install -m method -t claude-code -y
bmad-dashboard > ~/dashboard.log 2>&1 &
```

**6. Open the dashboard** on your own computer: <http://127.0.0.1:8765/v2>

You should see **Live** at the top and six BMAD roles. With BMAD 7.2.1 they are Mary (Analyst), Winston (Architect), Amelia (Developer), John (Product Manager), Sofia (Product Owner) and Sally (UX Designer).

**7. Put the team to work**

```bash
claude
```

Sign in when asked. Then ask for a role, for example `/bmad-agent-dev`, and give it something to do. Watch its card.

**Next time:** `docker start -ai factory`, then repeat only `cd ~/project`, the `bmad-dashboard` line and `claude`.

## What to expect

- A card lights when a role's skill is started. Work done without starting a role shows on the hub.
- Which role is working is inferred from the latest role started, so it can be wrong.
- Cards are quiet between your messages. That is the agent waiting for you.
- A command running in the background does not show.
- A document "flies" between cards only when one role reads a file another role wrote.
- If nothing appears, start `claude` **after** the dashboard, from your project folder.

## If something goes wrong

| Symptom | Try |
|---|---|
| Page does not open | Check the `-p 127.0.0.1:8765:8765` part of step 4, then `cat ~/dashboard.log` |
| No roles on the dashboard | Run step 5 in the folder where you start `claude` |
| Port 8765 already in use | Use `-p 127.0.0.1:8766:8765` and open port 8766 |

## What has and has not been tested

Checked on one Windows 11 PC with Docker on 2026-12-17:

- Step 2 builds with no cache, and step 3 builds from a fresh clone on that base.
- The tool check `.devcontainer/verify-advanced.sh` passes inside that image.
- The step 5 commands run in a fresh container, and the dashboard opens from the PC with six roles.
- A test event sent through the container's own hook reaches the dashboard and lights the right card.

**Not yet checked:** Claude Code signed in and working inside the container (steps 6 and 7 together), macOS or Linux hosts, a second computer, and the Edge browser. The screenshot above is from a session outside the container, with a larger custom team of thirteen roles.

## Security note

Only your own computer can open the dashboard when you keep `127.0.0.1:` in step 4. Other containers on the same Docker network can still reach it: in testing, a second container could read the events and add false ones. Do not run containers you do not trust beside this one.

## Why it matters

Seeing the work changes how you manage it. You notice the role that never gets called, the long silence that is really a long test run, and the moment a review happens, or doesn't. That visibility is something project managers have usually had to guess at.
