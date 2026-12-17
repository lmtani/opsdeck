.PHONY: help package-check package-check-service

help:
	@echo "make package-check          build the wheel, install it outside the clone and check that it serves"
	@echo "make package-check-service  the same, plus the background service for real (installed, answering, removed)"
	@echo "                            PORT=8790 chooses where the installed copy listens"

# What CI runs on Linux. Safe beside an installed OpsDeck: its own tool
# directory, data directory and port.
package-check:
	scripts/check-package.sh

# What the `macOS package` workflow runs, by hand (.github/workflows/macos.yml).
# Works on a Mac (launchd) and on Linux (systemd) too, and refuses to run when
# an OpsDeck service is installed: there is one per user.
package-check-service:
	scripts/check-package.sh --service
