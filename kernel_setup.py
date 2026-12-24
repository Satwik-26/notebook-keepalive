# Runs once inside each new kernel. Moves it to the notebook's folder, so open("data.csv") works.
def _keepalive_setup(shell):
    def go_to_notebook():
        file = shell.user_ns.get("__vsc_ipynb_file__")  # set by VS Code before the first cell
        if file:
            shell.events.unregister("post_execute", go_to_notebook)
            import os
            if os.path.isdir(os.path.dirname(file)):
                os.chdir(os.path.dirname(file))

    shell.events.register("post_execute", go_to_notebook)


_keepalive_setup(get_ipython())  # noqa: F821
del _keepalive_setup
