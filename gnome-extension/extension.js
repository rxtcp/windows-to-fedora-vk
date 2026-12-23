import Atk from 'gi://Atk';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {QuickToggle, SystemIndicator} from 'resource:///org/gnome/shell/ui/quickSettings.js';

const TITLE = 'Импорт из Windows';

export default class ReceiveVkExtension extends Extension {
    _running = false;

    enable() {
        const quickSettings = Main.panel.statusArea.quickSettings;
        this._indicator = new SystemIndicator();
        this._button = new QuickToggle({
            title: TITLE,
            iconName: 'folder-download-symbolic',
            accessible_role: Atk.Role.PUSH_BUTTON,
            toggleMode: false,
        });
        this._updateButton();
        this._button.connect('clicked', () => { void this._import(); });
        this._indicator.quickSettingsItems.push(this._button);
        quickSettings.addExternalIndicator(this._indicator);

        this._menu = quickSettings.menu;
        this._openSignal = this._menu.connect('open-state-changed', (_menu, open) => {
            if (open)
                this._placeAfterAdGuard();
        });
        this._placeAfterAdGuard();
    }

    disable() {
        this._menu.disconnect(this._openSignal);
        this._menu = null;
        this._openSignal = 0;
        this._button.destroy();
        this._button = null;
        this._indicator.destroy();
        this._indicator = null;
    }

    _placeAfterAdGuard() {
        const grid = this._button.get_parent();
        const adGuard = grid?.get_children().find(item => item.title === 'AdGuard VPN');
        if (adGuard && this._button.get_previous_sibling() !== adGuard)
            grid.set_child_above_sibling(this._button, adGuard);
    }

    _updateButton() {
        if (this._button) {
            this._button.reactive = !this._running;
            this._button.subtitle = this._running ? 'Получение файлов…' : null;
        }
    }

    async _import() {
        if (this._running)
            return;

        this._running = true;
        this._updateButton();
        try {
            const command = GLib.build_filenamev([
                GLib.get_home_dir(), 'Documents', 'helpers', 'Windows -> Linux',
                'vk-transfer', 'receive_vk.py',
            ]);
            const process = Gio.Subprocess.new([command],
                Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_PIPE);
            const [, stdout, stderr] = await new Promise((resolve, reject) => {
                process.communicate_utf8_async(null, null, (child, result) => {
                    try {
                        resolve(child.communicate_utf8_finish(result));
                    } catch (error) {
                        reject(error);
                    }
                });
            });
            if (!process.get_successful())
                throw new Error(stderr?.trim() || 'Команда импорта завершилась с ошибкой.');

            Main.notify(TITLE, stdout?.trim().split('\n').at(-1) || 'Импорт завершён.');
        } catch (error) {
            Main.notifyError(TITLE, error.message);
        } finally {
            this._running = false;
            this._updateButton();
        }
    }
}
