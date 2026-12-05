# Keyboard shortcuts

Every shortcut can be changed in **Tools → Keyboard Shortcuts** (`Ctrl+Alt+,`), or in
`~/.config/aether/config.json`. Each action takes one shortcut or a list of them; an empty list removes it:

```json
{
  "keybindings": {
    "file.trash": ["Del"],
    "file.delete": ["Shift+Del"],
    "view.toggle_hidden": ["Ctrl+H", "Alt+."],
    "go.up": ["Alt+Up"],
    "tools.palette": []
  }
}
```

Modifiers: `Ctrl`, `Alt`, `Shift`, `Meta` (Super). Names are case-insensitive, so `ctrl+shift+n` works too.
Shortcuts that conflict are listed in the editor and in the log. The editor can also import and export
shortcut sets as JSON files, which makes it easy to share them.

Keys like `Del`, `Backspace`, `Ctrl+C` and `Tab` only act on files while the file view has focus,
so they still work normally inside text fields.


## File

| Action | ID | Default |
|---|---|---|
| New Window | `file.new_window` | `Ctrl+N` |
| New Tab | `file.new_tab` | `Ctrl+T` |
| Close Tab | `file.close_tab` | `Ctrl+W` |
| New Folder | `file.new_folder` | `Ctrl+Shift+N`, `F10` |
| New File | `file.new_file` | `Ctrl+Alt+N` |
| Open | `file.open` | — |
| Open With | `file.open_with` | — |
| Open in New Tab | `file.open_new_tab` | `Ctrl+Return` |
| Open Terminal Here | `file.terminal` | `F4`, `Ctrl+Alt+T` |
| Rename | `file.rename` | `F2` |
| Move to Trash | `file.trash` | `Del` |
| Delete Permanently | `file.delete` | `Shift+Del` |
| Duplicate | `file.duplicate` | `Ctrl+D` |
| Create Link | `file.symlink` | — |
| Compress | `file.compress` | — |
| Extract Here | `file.extract_here` | — |
| Extract To | `file.extract_to` | — |
| Properties | `file.properties` | `Alt+Return` |
| Quit | `file.quit` | `Ctrl+Q` |

## Edit

| Action | ID | Default |
|---|---|---|
| Undo | `edit.undo` | `Ctrl+Z` |
| Cut | `edit.cut` | `Ctrl+X` |
| Copy | `edit.copy` | `Ctrl+C` |
| Paste | `edit.paste` | `Ctrl+V` |
| Copy Location | `edit.copy_path` | `Ctrl+Alt+C` |
| Select All | `edit.select_all` | `Ctrl+A` |
| Invert Selection | `edit.invert_selection` | `Ctrl+Shift+A` |
| Filter | `edit.filter` | `Ctrl+I` |
| Find Files | `edit.find` | `Ctrl+F` |
| Search File Contents | `edit.content_search` | `Ctrl+Shift+F` |
| Copy to Other Pane | `edit.copy_to_other` | `Shift+F5` |
| Move to Other Pane | `edit.move_to_other` | `Shift+F6` |

## View

| Action | ID | Default |
|---|---|---|
| Icons | `view.icons` | `Ctrl+1` |
| Compact | `view.compact` | `Ctrl+2` |
| Details | `view.details` | `Ctrl+3` |
| Zoom In | `view.zoom_in` | `Ctrl++`, `Ctrl+=` |
| Zoom Out | `view.zoom_out` | `Ctrl+-` |
| Reset Zoom | `view.zoom_reset` | `Ctrl+0` |
| Show Hidden Files | `view.toggle_hidden` | `Ctrl+H`, `Alt+.` |
| Split View | `view.split` | `F3` |
| Show Sidebar | `view.sidebar` | `F9` |
| Show Information Panel | `view.info_panel` | `F11` |
| Show Menubar | `view.menubar` | `Ctrl+M` |
| Reload | `view.refresh` | `F5`, `Ctrl+R` |
| Edit Location | `view.location` | `Ctrl+L`, `F6` |

## Go

| Action | ID | Default |
|---|---|---|
| Back | `go.back` | `Alt+Left`, `Back` |
| Forward | `go.forward` | `Alt+Right`, `Forward` |
| Up | `go.up` | `Alt+Up`, `Backspace` |
| Home | `go.home` | `Alt+Home` |
| Trash | `go.trash` | — |
| Root Folder | `go.root` | — |
| Next Tab | `go.next_tab` | `Ctrl+Tab`, `Ctrl+PgDown` |
| Previous Tab | `go.prev_tab` | `Ctrl+Shift+Tab`, `Ctrl+PgUp` |
| Switch Pane | `go.other_pane` | `Tab` |
| Add to Places | `go.bookmark_add` | `Ctrl+B` |

## Tools

| Action | ID | Default |
|---|---|---|
| Command Palette | `tools.palette` | `Ctrl+P`, `Ctrl+Shift+P` |
| Clipboard History | `tools.clipboard` | `Ctrl+Shift+V` |
| Re-index Content Search | `tools.reindex` | — |
| Settings | `tools.settings` | `Ctrl+,` |
| Keyboard Shortcuts | `tools.keybindings` | `Ctrl+Alt+,` |

## Help

| Action | ID | Default |
|---|---|---|
| Check for Updates | `help.updates` | — |
| About Aether | `help.about` | — |
