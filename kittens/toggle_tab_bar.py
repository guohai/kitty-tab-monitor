"""Toggle the tab bar in the Kitty OS window that received the shortcut."""

from kittens.tui.handler import result_handler


def main(args):
    pass


@result_handler(no_ui=True)
def handle_result(args, answer, target_window_id, boss):
    window = boss.window_id_map.get(target_window_id)
    if window is None:
        return
    manager = boss.os_window_map.get(window.os_window_id)
    if manager is None:
        return

    manager.tab_bar_hidden = not manager.tab_bar_hidden
    manager.layout_tab_bar()
    manager.resize(only_tabs=True)
    if not manager.tab_bar_hidden:
        manager.update_tab_bar_data()
