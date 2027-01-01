(function () {
  const inputByMode = {
    password_env: "env",
    password_file: "file",
    password: "password",
  };

  function showSelectedInput(select) {
    const scope = select.closest("[data-credential-scope]");
    if (!scope) return;
    scope.querySelectorAll("[data-cred]").forEach(function (container) {
      const active = container.dataset.cred === inputByMode[select.value];
      container.hidden = !active;
      container.querySelectorAll("input").forEach(function (input) {
        input.disabled = !active;
      });
    });
  }

  // Runs as a deferred script, so before HTMX fires its load requests: these
  // already submit the field.
  document.querySelectorAll("[data-credential-mode]").forEach(function (select) {
    showSelectedInput(select);
    select.addEventListener("change", function () {
      showSelectedInput(select);
    });
  });
})();
