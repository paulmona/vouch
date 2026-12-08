//
// AUTO-GENERATED FILE, DO NOT MODIFY!
//
// @dart=2.18

// ignore_for_file: unused_element, unused_import
// ignore_for_file: always_put_required_named_parameters_first
// ignore_for_file: constant_identifier_names
// ignore_for_file: lines_longer_than_80_chars

part of vouch_api;

class ApiCallRaw {
  /// Returns a new [ApiCallRaw] instance.
  ApiCallRaw({
    required this.contentType,
    required this.sizeBytes,
    required this.truncated,
    required this.binary,
    required this.text,
  });

  String? contentType;

  /// The whole body's length in bytes.
  ///
  /// Minimum value: 0
  int sizeBytes;

  /// True when `text` is only the start of the body. Mark it clearly.
  bool truncated;

  /// True when the body is not text that can be shown: show its type and size only.
  bool binary;

  /// The first 8192 bytes at most, as UTF-8. Cut on a character boundary, never inside a multi-byte sequence, so it never has a U+FFFD from the cut. May have line breaks and tabs. Null when `binary` is true.
  String? text;

  @override
  bool operator ==(Object other) =>
      identical(this, other) ||
      other is ApiCallRaw &&
          other.contentType == contentType &&
          other.sizeBytes == sizeBytes &&
          other.truncated == truncated &&
          other.binary == binary &&
          other.text == text;

  @override
  int get hashCode =>
      // ignore: unnecessary_parenthesis
      (contentType == null ? 0 : contentType!.hashCode) +
      (sizeBytes.hashCode) +
      (truncated.hashCode) +
      (binary.hashCode) +
      (text == null ? 0 : text!.hashCode);

  @override
  String toString() =>
      'ApiCallRaw[contentType=$contentType, sizeBytes=$sizeBytes, truncated=$truncated, binary=$binary, text=$text]';

  Map<String, dynamic> toJson() {
    final json = <String, dynamic>{};
    if (this.contentType != null) {
      json[r'content_type'] = this.contentType;
    } else {
      json[r'content_type'] = null;
    }
    json[r'size_bytes'] = this.sizeBytes;
    json[r'truncated'] = this.truncated;
    json[r'binary'] = this.binary;
    if (this.text != null) {
      json[r'text'] = this.text;
    } else {
      json[r'text'] = null;
    }
    return json;
  }

  /// Returns a new [ApiCallRaw] instance and imports its values from
  /// [value] if it's a [Map], null otherwise.
  // ignore: prefer_constructors_over_static_methods
  static ApiCallRaw? fromJson(dynamic value) {
    if (value is Map) {
      final json = value.cast<String, dynamic>();

      // Ensure that the map contains the required keys.
      // Note 1: the values aren't checked for validity beyond being non-null.
      // Note 2: this code is stripped in release mode!
      assert(() {
        assert(json.containsKey(r'content_type'),
            'Required key "ApiCallRaw[content_type]" is missing from JSON.');
        assert(json.containsKey(r'size_bytes'),
            'Required key "ApiCallRaw[size_bytes]" is missing from JSON.');
        assert(json[r'size_bytes'] != null,
            'Required key "ApiCallRaw[size_bytes]" has a null value in JSON.');
        assert(json.containsKey(r'truncated'),
            'Required key "ApiCallRaw[truncated]" is missing from JSON.');
        assert(json[r'truncated'] != null,
            'Required key "ApiCallRaw[truncated]" has a null value in JSON.');
        assert(json.containsKey(r'binary'),
            'Required key "ApiCallRaw[binary]" is missing from JSON.');
        assert(json[r'binary'] != null,
            'Required key "ApiCallRaw[binary]" has a null value in JSON.');
        assert(json.containsKey(r'text'),
            'Required key "ApiCallRaw[text]" is missing from JSON.');
        return true;
      }());

      return ApiCallRaw(
        contentType: mapValueOfType<String>(json, r'content_type'),
        sizeBytes: mapValueOfType<int>(json, r'size_bytes')!,
        truncated: mapValueOfType<bool>(json, r'truncated')!,
        binary: mapValueOfType<bool>(json, r'binary')!,
        text: mapValueOfType<String>(json, r'text'),
      );
    }
    return null;
  }

  static List<ApiCallRaw> listFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final result = <ApiCallRaw>[];
    if (json is List && json.isNotEmpty) {
      for (final row in json) {
        final value = ApiCallRaw.fromJson(row);
        if (value != null) {
          result.add(value);
        }
      }
    }
    return result.toList(growable: growable);
  }

  static Map<String, ApiCallRaw> mapFromJson(dynamic json) {
    final map = <String, ApiCallRaw>{};
    if (json is Map && json.isNotEmpty) {
      json = json.cast<String, dynamic>(); // ignore: parameter_assignments
      for (final entry in json.entries) {
        final value = ApiCallRaw.fromJson(entry.value);
        if (value != null) {
          map[entry.key] = value;
        }
      }
    }
    return map;
  }

  // maps a json object with a list of ApiCallRaw-objects as value to a dart map
  static Map<String, List<ApiCallRaw>> mapListFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final map = <String, List<ApiCallRaw>>{};
    if (json is Map && json.isNotEmpty) {
      // ignore: parameter_assignments
      json = json.cast<String, dynamic>();
      for (final entry in json.entries) {
        map[entry.key] = ApiCallRaw.listFromJson(
          entry.value,
          growable: growable,
        );
      }
    }
    return map;
  }

  /// The list of required keys that must be present in a JSON.
  static const requiredKeys = <String>{
    'content_type',
    'size_bytes',
    'truncated',
    'binary',
    'text',
  };
}
