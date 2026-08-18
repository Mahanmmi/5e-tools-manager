"""5etools-mgr — a self-host manager for a 5etools instance.

Capabilities:
  * update      Pull the site (src + img) and the homebrew repos, upgrade installed
                brews to their latest upstream version, rebuild the production service
                worker (and SEO pages), and reset ownership.
  * brew        Interactively browse / search / install / uninstall homebrew from
                TheGiddyLimit/homebrew (fuzzy multi-select; installed pre-checked).
                Resolves brew dependencies and rewrites image URLs to locally-served paths.
  * install     One-shot wiring: install Node, clone any missing repos, build the site,
                configure nginx image serving, symlink the CLI onto PATH.

Everything is driven by a TOML config so the same tool works on any host. See
`config.example.toml`. Run `5etools-mgr config` to see the resolved configuration.
"""

__version__ = "1.7.0"
