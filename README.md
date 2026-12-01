# DivergenceMeter
Analyzing real-world news, tries to estimate the current divergence value of the world in Steins;Gate terms.
<div id="divergence-meter" style="cursor: pointer;">
  <img alt="Digit 0" class="digit" src="https://divergence.nyarchlinux.moe/images/11.gif" width="10%">
  <img alt="Digit 1" class="digit" src="https://divergence.nyarchlinux.moe/images/12.gif" width="10%">
  <img alt="Digit 2" class="digit" src="https://divergence.nyarchlinux.moe/images/11.gif" width="10%">
  <img alt="Digit 3" class="digit" src="https://divergence.nyarchlinux.moe/images/12.gif" width="10%">
  <img alt="Digit 4" class="digit" src="https://divergence.nyarchlinux.moe/images/11.gif" width="10%">
  <img alt="Digit 5" class="digit" src="https://divergence.nyarchlinux.moe/images/12.gif" width="10%">
  <img alt="Digit 6" class="digit" src="https://divergence.nyarchlinux.moe/images/11.gif" width="10%">
  <img alt="Digit 7" class="digit" src="https://divergence.nyarchlinux.moe/images/12.gif" width="10%">
</div>

- [Website](https://divergence.nyarchlinux.moe)
- [API Documentation](https://divergence.nyarchlinux.moe/docs.html)
- [Features](#features)
- [Screenshots](#screenshots)
- [Worldline Calculation](#worldline-calculation)
- [Python Example](https://github.com/FrancescoCaracciolo/DivergenceMeter/blob/main/src/client/client.py)
- [Credits](#credits)

## Run it locally (this fork)

This fork replaces the public API with a self-hosted backend. The server is
stdlib-only Python: no build step, no pip install, no external service. It still
pulls live headlines from the internet.

- Fetches 9 world/science RSS feeds every 15 minutes into `data/divergence.db`.
- Estimates the worldline with the equations below.
- Adds a **conflict monitor**: separate conventional-war and nuclear-war risk
  estimates with a likely time window, computed from the same headlines.
- Scores with weighted phrases (not single keywords), ignores non-escalation
  contexts (`war on drugs`, military drills, podcasts), decays stories by age
  and credits events reported by several independent outlets.
- Shows the live **Doomsday Clock** seconds-to-midnight from the Bulletin of the
  Atomic Scientists, re-read every 6 hours.
- Serves the upstream site and the API on one origin.

```bash
./setup-divergence-meter.sh up       # foreground, ctrl-c to stop
./setup-divergence-meter.sh start    # detached (survives the terminal)
./setup-divergence-meter.sh status
./setup-divergence-meter.sh stop
```

Open <http://localhost:8000>. Pass `--port 9000` to change the port, or
`--offline` to serve cached data without fetching.

One-file install on another machine (needs `bash`, `git`, `python3`, internet):

```bash
bash dm-one.sh
```

API: `/api/divergence`, `/api/news`, `/api/plot`, `/api/conflict`.
Runtime data and logs stay in `data/` (gitignored).

### Docker / NAS

```bash
docker build -t divergence-meter .
docker run -d --name divergence-meter -p 8000:8000 \
  -v "$PWD/data:/app/data" --restart unless-stopped divergence-meter
```

or `docker compose up -d`. The image listens on `0.0.0.0:8000`, keeps its
database in `/app/data`, and publishes to
`ghcr.io/bubbelvoid-tech/divergencemeter:latest` on every push to `main` by
`.github/workflows/container.yml`. A bare `docker run` without the volume loses
its history when the container is replaced.

TrueNAS SCALE (Apps → Discover → Custom App → Install via YAML):

```yaml
services:
  divergence-meter:
    image: ghcr.io/bubbelvoid-tech/divergencemeter:latest
    pull_policy: always
    ports:
      - "8000:8000"
    volumes:
      - /mnt/tank/apps/divergence/data:/app/data
    restart: unless-stopped
```

`pull_policy: always` matters: without it a redeploy reuses the image already on
disk, so updates silently do nothing.

The image tag is public, so it pulls anonymously. If a pull ever fails with
`401 unauthorized`, check GitHub → your profile → Packages → `divergencemeter`
→ Package settings → Visibility. The `/mnt/...` path must already exist on the
host; point it at a dataset you can see in the UI.

### Updating a running install

Code changes travel as a new image; the database lives in the mounted dataset,
so history survives. Every push to `main` rebuilds `:latest` in ~1 minute.

Apply it to TrueNAS: *Apps → divergence-meter → Edit → Save*. That recreates
the app and, with `pull_policy: always`, fetches the new image. Or from the
TrueNAS shell:

```bash
docker pull ghcr.io/bubbelvoid-tech/divergencemeter:latest
```

then *Stop → Start* the app in the UI.

Non-container installs update with `git pull` inside the checkout, then
`./setup-divergence-meter.sh stop && ./setup-divergence-meter.sh start`.
`dm-one.sh` already pulls on every run.

### Differences from upstream

- Local backend implementing the equations below; the original server was not published.
- Conflict monitor and its history.
- `/api/plot` is a self-contained SVG chart (no Plotly CDN).
- Feed scoring and story clustering are heuristics, not a forecast.

Upstream is GPLv3 and this fork stays GPLv3. See [LICENSE](LICENSE).

## Features

- <img alt="Digit 0" class="digit" src="https://divergence.nyarchlinux.moe/images/11.gif" width="5px" /> <img alt="Digit 0" class="digit" src="https://divergence.nyarchlinux.moe/images/12.gif" width="5px" /> The website can be visited at <a href="https://divergence.nyarchlinux.moe">https://divergence.nyarchlinux.moe</a>. 
- 🔄 **Auto Updated**: the counter updates itself every 15 minutes
- 🗞 **News Table**: see how our world news affect the timeline
- 📊 **Plot**: displaying the estimations of the worldline over time
- 🔉 **Sound**: Sound from the VN is played when the estimation of the worldline is changed
- 🪶 **Lite mode**: <a href="https://divergence.nyarchlinux.moe/lite.html">a lite mode is available</a>, not displaying the plot that takes resources
- 🛠 **Free & Public API**: Integrate our mesurements in your projects. Create custom widgets, real world divergence meter, apps and much more with it!  
The divergence counter refreshes automatically every 15 minutes. <a href="https://divergence.nyarchlinux.moe/docs.html">API Docs</a>
- ⏳ **Analysis interval**: every 15 minutes, the current world news are analyzed in order to estimate the current worldline divergence

## Screenshots
**Divergence Meter**
![image](https://github.com/user-attachments/assets/4dfacc07-6d5e-4e66-9450-ada057e17725)

**Worldline Status Report**
![image](https://github.com/user-attachments/assets/2ee7c178-d182-4075-a9be-5e298bf83dbb)

**Divergence Plot**
![image](https://github.com/user-attachments/assets/abe100b6-4d88-46de-838a-f2a8227be1aa)

## Worldline calculation
In Steins;Gate, the divergence is calculated using the difference in gravity value between worldlines.
Since I don't have the Reading Steiner (at least to my knowledge), and I have not travelled to any worldline yet, the worldline is **estimated** using 
world news. The news are taken from multiple RSS feeds featuring world news, science news and local news.

**Spoiler Alert**: The equations you are going to see are based on an interpretation on some equations given in Chaos;Head. The equations per-se are not a spoiler, but searching them might result in spoilers to the Chaos;Head Visual Novel. Also, some of these concepts might be lite spoilers to Steins;Gate VNs.

**Note**: some of the theories here are made up in a way that they are coherent with the SciAdv series.

#### Base Theory
**Assumption**: every event $e$ has an independent divergence $d$. It is the worldline in which event $e$ has the strongest attractor. Minor events do not have a proper attractor field, but they influence other worldlines.
For example, in Steins;Gate, the Sern dystopia has an independent divergence of 0. The nearest a worldline is to 0, the quicker it gets to that result.

#### News Analysis
Each news documents that an event $e$ happened. (The fact that a news has been published, can be considered by itself an event $e$).
Each news is categorized in an attractor field (for example $\alpha$, $\beta$,...) based on what is the most likely attractor field it beongs to. Also, to each news is given an impact $Im$, that states how impactful is a news for its attractor field, and a Field attraction $Fa$, that states how near it is to the center of the attraction field.

#### Independent Divergence Calculation
1. In order to calculate the independent divergence of an event $e$, we start from the $Ir2$ equation:

$$Ir2 = fun^{10}*int^{40}$$

That, form Chaos;Head, is the bases equation that causes the world to diverge.
In the VN, the meaning of this equation is not explained (except for the fact that Ir2 means "eyes are two"). Considering that it is related to the Dirac Sea, a possible explaination is the following:
- $Ir$ is the Information Rate of the Vacuum region. Higher information rate implies a more complex and dynamic vacuum structure.
- $fun$ is the Field Uniformity Number. A less uniform field could mean more gradients, potentials, and thus, more energy available for particle creation and interactions. 
- $int$ is the Interconnectedness of Dirac Sea states. This represents the degree to which the negative energy states within the Dirac Sea are linked or correlated. 

We can assume that the divergence $d$ is the result of a change in the vacuum's Information state, since also gravity is affected.
Therefore, we might assume that $d \propto Ir$. There exists some constant $k_1$ such that:

$$d = k_1 * Ir2$$

2. We substitute the given expression for $Ir2$ into our definition of $d$:

  $$d = k_1 \cdot (fun^{10} * int^{40})$$

3. Now, we assume the following relations:
    *   **Impact (`Im`) and Uniformity (`fun`):** A highly impactful news event ($Im$) would disrupt the local vacuum field, decreasing its uniformity ($fun$). We can model this as an inverse relationship:

        $$fun = \frac{C_f}{Im}$$

        Where $C_f$ is a constant.
    *   **Field Attraction ($Fa$) and Interconnectedness ($int$):** A strong attraction ($Fa$) towards the attractor center implies the event $e$ is creating efficient pathways within the Dirac Sea states along that direction, increasing local interconnectedness ($int$). We model this as a direct relationship:

        $$int = C_i \cdot Fa$$

        Where $C_i$ is a constant

4. We substitute the formulas above in the expression
    Substitute the expressions for $fun$ and $int$ (from step 3) into the formula for $d$ (from step 2):
   
    $$d = k_1 \cdot \left( \left( \frac{C_f}{Im} \right)^{10} \cdot (C_i \cdot Fa)^{40} \right)$$

5. In the end, we simplify the expression combining the constants:

    $$d = k_1 \cdot \left( \frac{C_f^{10}}{Im^{10}} \cdot C_i^{40} \cdot Fa^{40} \right)$$

    $$d = (k_1 \cdot C_f^{10} \cdot C_i^{40}) \cdot \frac{Fa^{40}}{Im^{10}}$$

6. We create a new constant, called Divergence Constant $K_d = k_1 \cdot C_f^{10} \cdot C_i^{40}$
    The final formula for calculating the independent divergence $d$ is:
   
    $$d = K_d \frac{Fa^{40}}{Im^{10}}$$

#### Worldline Update
In order to estimate the current worldline, we have to analyze news as soon as they arrive, and update the current divergence based on the independent divergence of those news.
For this purpose, a modified version of Weighted Online Gradient Descent is used.

$$d(t) = d(t-1) - Im * \eta \nabla L(d(t-1))$$

## Credits
- [Steins;Gate Wiki](https://steins-gate.fandom.com/wiki/Steins;Gate_Wiki) for some informations about divergence
- [LuqueDaniel/Divergence-Meter](https://github.com/LuqueDaniel/Divergence-Meter/tree/master) for images and gifs
- [SciAdv Series](https://wikipedia.org/wiki/Science_Adventure) for being peak

If you want to support the project, leave a ⭐️

Made with ❤️ by <a href="https://nyarchlinux.moe">Nyarch Linux</a> lead developer
