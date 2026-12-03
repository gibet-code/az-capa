const createSharedApp = app;
app = function () {
  const root = createSharedApp();
  root.demo = { referenceTime: demoTransport.referenceTime };
  const applyRoute = root.applyRoute;
  root.applyRoute = function (loadReport = true) {
    const allowed = ["#/odcr/coverage", "#/odcr/usage"];
    if (!allowed.includes(window.location.hash)) {
      window.history.replaceState(null, "", "#/odcr/coverage");
    }
    return applyRoute.call(this, loadReport);
  };
  const initializePreferences = root.initializePreferences;
  root.initializePreferences = function (user) {
    initializePreferences.call(this, user, demoTransport.preferencesKey);
  };
  root.resetDemo = function () {
    try {
      demoTransport.reset();
      window.location.hash = "#/odcr/coverage";
      window.location.reload();
    } catch (error) {
      this.notify(`Could not reset demo: ${error.message}`);
    }
  };
  document.title = "Azure Capacity - ODCR Demo";
  return root;
};
