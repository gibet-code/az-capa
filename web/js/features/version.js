const RELEASES_API = "https://api.github.com/repos/gibet-code/az-capa/releases/latest";
const RELEASES_URL = "https://github.com/gibet-code/az-capa/releases/tag/";

function stableVersionParts(version) {
  const match = /^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.exec(version);
  if (!match) return null;
  const parts = match.slice(1).map(Number);
  return parts.every(Number.isSafeInteger) ? parts : null;
}

function isNewerVersion(current, latest) {
  const installed = stableVersionParts(current);
  const available = stableVersionParts(latest);
  if (!installed || !available) return false;
  for (let i = 0; i < installed.length; i++) {
    if (available[i] !== installed[i]) return available[i] > installed[i];
  }
  return false;
}

function createVersionFeature() {
  return {
    appVersion: APP_VERSION,
    latestVersion: "",
    releaseUrl: "",
    versionCheckMessage: "Checking for updates.",
    async checkForUpdates() {
      if (this.demo || !stableVersionParts(this.appVersion)) {
        this.versionCheckMessage = "Update checks require a versioned release build.";
        return;
      }
      try {
        const response = await fetch(RELEASES_API, {
          credentials: "omit",
          referrerPolicy: "no-referrer",
          headers: { Accept: "application/vnd.github+json" },
        });
        if (!response.ok) throw new Error(`GitHub returned HTTP ${response.status}`);
        const release = await response.json();
        if (!release || typeof release.tag_name !== "string" || !stableVersionParts(release.tag_name)
            || release.draft !== false || release.prerelease !== false) {
          throw new Error("GitHub returned an invalid stable release.");
        }
        if (isNewerVersion(this.appVersion, release.tag_name)) {
          this.latestVersion = release.tag_name;
          this.releaseUrl = RELEASES_URL + encodeURIComponent(release.tag_name);
          this.versionCheckMessage = `Version ${release.tag_name} is available.`;
        } else {
          this.versionCheckMessage = "No newer stable release found.";
        }
      } catch (error) {
        this.versionCheckMessage = "Update check unavailable; check GitHub releases manually.";
        console.warn("Azure Capacity update check failed:", error);
      }
    },
  };
}
