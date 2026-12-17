"""Use the local folder's saved Nautilus ordering for Eye of GNOME navigation."""

from functools import cache

from gi.repository import Eog, Gio, GLib, GObject, Gtk

SORT_BY = "metadata::nautilus-icon-view-sort-by"
REVERSED = "metadata::nautilus-icon-view-sort-reversed"
IMAGE = Eog.ListStoreColumn.EOG_IMAGE
ATTRIBUTES = {
    "size": "standard::size",
    "type": "standard::fast-content-type",
    "date_modified": "time::modified",
    "date_accessed": "time::access",
    "date_created": "time::created",
}


def folder_order(folder):
    # Downloads has its own default even with no metadata on the directory.
    downloads = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
    column, reverse = "name", False
    if folder.get_path() == downloads:
        column, reverse = "date_modified", True
    elif Gio.SettingsSchemaSource.get_default().lookup("org.gnome.nautilus.preferences", True):
        settings = Gio.Settings.new("org.gnome.nautilus.preferences")
        order = settings.get_string("default-sort-order")
        column = {"mtime": "date_modified", "atime": "date_accessed",
                  "btime": "date_created"}.get(order, order)
        reverse = settings.get_boolean("default-sort-in-reverse-order")

    try:
        info = folder.query_info(f"{SORT_BY},{REVERSED}", Gio.FileQueryInfoFlags.NONE)
    except GLib.Error:
        return column, reverse
    column = info.get_attribute_string(SORT_BY) or column
    if info.has_attribute(REVERSED):
        reverse = info.get_attribute_string(REVERSED) == "true"
    return column.removesuffix("_full"), reverse


def sort_key(file, column):
    name = GLib.filename_display_name(file.get_basename())
    # Nautilus puts dot and hash names last and breaks ties by natural name.
    by_name = (name.startswith((".", "#")), GLib.utf8_collate_key_for_filename(name, -1))
    if column == "name":
        return by_name
    attribute = ATTRIBUTES[column]
    try:
        info = file.query_info(attribute, Gio.FileQueryInfoFlags.NONE)
        if column == "type":
            mime = info.get_attribute_string(attribute)
            value = GLib.utf8_collate_key(Gio.content_type_get_description(mime), -1) if mime else ""
        else:
            value = info.get_attribute_uint64(attribute)
    except GLib.Error:
        value = "" if column == "type" else 0
    return value, by_name


def comparator(column):
    # GTK compares each image many times. Read its attributes once per gallery.
    @cache
    def file_key(file):
        return sort_key(file, column)

    def key(model, tree_iter):
        image = model.get_value(tree_iter, IMAGE)
        if image is None:  # an empty row while EOG inserts a new image
            return ()
        return file_key(image.get_file())

    def compare(model, left, right, data):
        a, b = key(model, left), key(model, right)
        return (a > b) - (a < b)

    return compare


class NautilusSort(GObject.Object, Eog.WindowActivatable):
    window = GObject.Property(type=Eog.Window)
    pending = None

    def do_activate(self):
        view = self.window.get_thumb_view()
        self.handler = view.connect("notify::model", self.model_changed)
        self.model_changed(view, None)

    def model_changed(self, view, param):
        # EOG selects the opened image by its original index just after setting
        # the model. Let that finish so GTK keeps the same image selected.
        if self.pending is None:
            self.pending = GLib.idle_add(self.apply_order)

    def apply_order(self):
        self.pending = None
        store = self.window.get_thumb_view().get_model()
        if store is None or len(store) == 0:
            return
        folder = store[0][IMAGE].get_file().get_parent()
        if not folder or not folder.is_native():
            return
        if any(not row[IMAGE].get_file().has_parent(folder) for row in store):
            return
        column, reverse = folder_order(folder)
        if column != "name" and column not in ATTRIBUTES:
            return
        store.set_sort_func(IMAGE, comparator(column), None)
        store.set_sort_column_id(IMAGE, Gtk.SortType.DESCENDING if reverse else Gtk.SortType.ASCENDING)

    def do_deactivate(self):
        if self.pending is not None:
            GLib.source_remove(self.pending)
            self.pending = None
        view = self.window.get_thumb_view()
        view.disconnect(self.handler)
        store = view.get_model()
        if store is not None:
            store.set_sort_column_id(Gtk.TREE_SORTABLE_DEFAULT_SORT_COLUMN_ID, Gtk.SortType.ASCENDING)
