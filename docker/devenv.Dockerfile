# Mod Studio task sandbox image: Claude Code + minecraft-dev MCP + JDK 8/17/21 (+25 for Gradle) +
# Gradle runtime deps + Xvfb/evilwm/Mesa llvmpipe + Python tools (art/resources).
# Contains no secrets: provider keys/URLs/models arrive as container env at run time.
# Debian 13 (trixie) base since 2026-11-04: the bookworm image had 70 vulnerable packages / 369 CVEs in docker
# scout, mostly without a Debian 12 fix (VERIFICATION §15). The window manager is evilwm (9 X libraries) instead
# of openbox, whose imlib2 pulled in ghostscript, cups, libheif, libtiff, jpeg-xl and librsvg; evilwm only needs an X
# core font (xfonts-base) and exits without one. pip and npm are build tools only and are removed from the final image.

FROM eclipse-temurin:8u504-b01-jdk-jammy AS jdk8
FROM eclipse-temurin:17.0.20_8-jdk-jammy AS jdk17
FROM eclipse-temurin:21.0.12_8-jdk-jammy AS jdk21
# Gradle runtime only: Fabric Loom 1.19.x requires a Java 25 JVM to run Gradle (games still use 17/21).
FROM eclipse-temurin:25.0.4_7-jdk-jammy AS jdk25

# ---- npm tools (Claude Code CLI, skills CLI, MCP) built with compilers available
FROM node:22.23.4-trixie-slim AS npmtools
RUN apt-get update && apt-get install -y --no-install-recommends python3 make g++ ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
COPY config/ /build/config/
COPY vendor/ /build/vendor/
COPY docker/install-npm-tools.mjs /build/install-npm-tools.mjs
RUN node /build/install-npm-tools.mjs

# ---- pinned MDK / template archives (sha256 verified against profiles/) and the game-test MCP's
# in-game bridge mod jars (pinned upstream release + vendor/ patch, see scripts/patch_mcp_bridge.py)
FROM python:3.12.16-slim-bookworm AS templates
COPY --from=jdk21 /opt/java/openjdk /opt/jdk/21
COPY profiles/ /build/profiles/
COPY scripts/fetch_templates.py scripts/patch_mcp_bridge.py /build/
COPY config/mcp.json /build/mcp.json
COPY vendor/mcp/minecraft-mod/ /build/vendor/mcp/minecraft-mod/
RUN python /build/fetch_templates.py --profiles /build/profiles --dest /opt/modstudio/templates \
      --mcp-config /build/mcp.json --mcp-dest /opt/modstudio/mcp-game-mods --root /build --jdk /opt/jdk/21

# ---- final image
FROM node:22.23.4-trixie-slim
ARG AGENT_UID=1000
ARG AGENT_GID=1000

# Graphics/runtime libraries for LWJGL3 Minecraft clients on Xvfb + Mesa llvmpipe,
# plus git/unzip/procps for development and tini as PID 1 reaper.
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends \
      ca-certificates curl git unzip zip procps tini xz-utils file less \
      python3 python3-venv \
      xvfb xauth x11-utils mesa-utils evilwm xfonts-base \
      libgl1 libgl1-mesa-dri libglx-mesa0 libegl1 libgles2 libglu1-mesa \
      libx11-6 libxext6 libxrender1 libxtst6 libxi6 libxrandr2 libxcursor1 libxinerama1 libxxf86vm1 \
      libxkbcommon0 libxcb1 libfreetype6 fontconfig fonts-dejavu-core \
      libopenal1 libasound2t64 libpulse0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=jdk8  /opt/java/openjdk /opt/jdk/8
COPY --from=jdk17 /opt/java/openjdk /opt/jdk/17
COPY --from=jdk21 /opt/java/openjdk /opt/jdk/21
COPY --from=jdk25 /opt/java/openjdk /opt/jdk/25
COPY --from=npmtools /opt/modstudio/npm /opt/modstudio/npm
COPY --from=templates /opt/modstudio/templates /opt/modstudio/templates
COPY --from=templates /opt/modstudio/mcp-game-mods /opt/modstudio/mcp-game-mods

COPY requirements-runner.txt /tmp/requirements-runner.txt
# pip is only needed here: uninstall it from the venv and drop python3-venv (and the pip/setuptools wheels it
# brings) once the packages are in. Nothing installs Python packages at task time.
RUN python3 -m venv /opt/modstudio/venv \
    && /opt/modstudio/venv/bin/pip install --no-cache-dir --disable-pip-version-check -r /tmp/requirements-runner.txt \
    && /opt/modstudio/venv/bin/python -m pip uninstall -y --disable-pip-version-check pip \
    && rm /tmp/requirements-runner.txt \
    && apt-get purge -y --auto-remove python3-venv \
    && rm -rf /var/lib/apt/lists/* /root/.cache

# The node image already owns uid/gid 1000 as "node"; repurpose it as "agent".
RUN set -eux; \
    if getent passwd node >/dev/null; then userdel node; fi; \
    if getent group ${AGENT_GID} >/dev/null; then groupdel "$(getent group ${AGENT_GID} | cut -d: -f1)"; fi; \
    groupadd -g ${AGENT_GID} agent; \
    useradd -u ${AGENT_UID} -g ${AGENT_GID} -d /home/agent -M -s /bin/bash agent; \
    mkdir -p /home/agent /workspace /state/claude /cache/gradle /cache/mcp /task/in /task/out /opt/modstudio/seed; \
    chown agent:agent /home/agent /workspace /state/claude /cache/gradle /cache/mcp /task/out /opt/modstudio/seed

COPY msshared/ /opt/modstudio/msshared/
COPY runner/ /opt/modstudio/runner/
COPY profiles/ /opt/modstudio/profiles/
COPY config/ /opt/modstudio/config/
COPY vendor/ /opt/modstudio/vendor/
RUN sed -i 's/\r$//' /opt/modstudio/runner/bin/* \
    && chmod 0755 /opt/modstudio/runner/bin/* \
    && ln -s /opt/modstudio/runner/bin/claude /usr/local/bin/claude \
    && ln -s /opt/modstudio/runner/bin/mcart /usr/local/bin/mcart \
    && ln -s /opt/modstudio/runner/bin/mcres /usr/local/bin/mcres \
    && ln -s /opt/modstudio/runner/bin/modstudio-selfcheck /usr/local/bin/modstudio-selfcheck

ENV PATH=/opt/modstudio/runner/bin:/opt/modstudio/venv/bin:/opt/modstudio/npm/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONPATH=/opt/modstudio \
    PYTHONDONTWRITEBYTECODE=1 \
    LANG=C.UTF-8 \
    MODSTUDIO_SEED=/opt/modstudio/seed \
    LIBGL_ALWAYS_SOFTWARE=1 \
    GALLIUM_DRIVER=llvmpipe \
    HOME=/home/agent \
    CLAUDE_CONFIG_DIR=/state/claude \
    CLAUDE_CODE_PROJECT_DIR_NAME=workspace \
    CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1

# Build-time seed: register the system MCP for the user that runs Claude, verify it with
# `claude mcp list` and a real initialize/tools/list handshake, install pinned skills.
# The seed is copied idempotently into each project's config dir at task start.
USER agent
RUN /opt/modstudio/venv/bin/python -m runner.seed_build
USER root
RUN chown -R root:root /opt/modstudio/seed && chmod -R a+rX,go-w /opt/modstudio/seed
# npm/corepack/yarn from the node image are not used at task time (the tools above run with node directly)
# and npm's own dependencies carried most of the npm CVEs.
RUN rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack \
      /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack /usr/local/bin/yarn /usr/local/bin/yarnpkg \
    && test -x /opt/modstudio/npm/bin/claude && test -x /opt/modstudio/npm/bin/minecraft-mod-mcp

USER agent
WORKDIR /workspace
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "/opt/modstudio/runner/bin/entrypoint"]
CMD ["task"]
