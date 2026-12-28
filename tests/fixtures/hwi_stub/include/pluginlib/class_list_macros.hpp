#pragma once
// pluginlib registration is a link-time concern; the stub only checks that both
// types exist. Like the real macro, the expansion carries its own semicolon.
#define PLUGINLIB_EXPORT_CLASS(class_type, base_class_type) \
  static_assert(sizeof(class_type) > 0 && sizeof(base_class_type) > 0, "plugin types");
