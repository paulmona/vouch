//
// AUTO-GENERATED FILE, DO NOT MODIFY!
//
// @dart=2.18

// ignore_for_file: unused_element, unused_import
// ignore_for_file: always_put_required_named_parameters_first
// ignore_for_file: constant_identifier_names
// ignore_for_file: lines_longer_than_80_chars

part of vouch_api;

class GrantChange {
  /// Returns a new [GrantChange] instance.
  GrantChange({
    required this.change,
    required this.grantName,
    required this.before,
    required this.after,
  });

  /// `added` has only `after`, `removed` has only `before`, `changed` has both.
  GrantChangeChangeEnum change;

  String grantName;

  GrantSnapshot? before;

  GrantSnapshot? after;

  @override
  bool operator ==(Object other) =>
      identical(this, other) ||
      other is GrantChange &&
          other.change == change &&
          other.grantName == grantName &&
          other.before == before &&
          other.after == after;

  @override
  int get hashCode =>
      // ignore: unnecessary_parenthesis
      (change.hashCode) +
      (grantName.hashCode) +
      (before == null ? 0 : before!.hashCode) +
      (after == null ? 0 : after!.hashCode);

  @override
  String toString() =>
      'GrantChange[change=$change, grantName=$grantName, before=$before, after=$after]';

  Map<String, dynamic> toJson() {
    final json = <String, dynamic>{};
    json[r'change'] = this.change;
    json[r'grant_name'] = this.grantName;
    if (this.before != null) {
      json[r'before'] = this.before;
    } else {
      json[r'before'] = null;
    }
    if (this.after != null) {
      json[r'after'] = this.after;
    } else {
      json[r'after'] = null;
    }
    return json;
  }

  /// Returns a new [GrantChange] instance and imports its values from
  /// [value] if it's a [Map], null otherwise.
  // ignore: prefer_constructors_over_static_methods
  static GrantChange? fromJson(dynamic value) {
    if (value is Map) {
      final json = value.cast<String, dynamic>();

      // Ensure that the map contains the required keys.
      // Note 1: the values aren't checked for validity beyond being non-null.
      // Note 2: this code is stripped in release mode!
      assert(() {
        assert(json.containsKey(r'change'),
            'Required key "GrantChange[change]" is missing from JSON.');
        assert(json[r'change'] != null,
            'Required key "GrantChange[change]" has a null value in JSON.');
        assert(json.containsKey(r'grant_name'),
            'Required key "GrantChange[grant_name]" is missing from JSON.');
        assert(json[r'grant_name'] != null,
            'Required key "GrantChange[grant_name]" has a null value in JSON.');
        assert(json.containsKey(r'before'),
            'Required key "GrantChange[before]" is missing from JSON.');
        assert(json.containsKey(r'after'),
            'Required key "GrantChange[after]" is missing from JSON.');
        return true;
      }());

      return GrantChange(
        change: GrantChangeChangeEnum.fromJson(json[r'change'])!,
        grantName: mapValueOfType<String>(json, r'grant_name')!,
        before: GrantSnapshot.fromJson(json[r'before']),
        after: GrantSnapshot.fromJson(json[r'after']),
      );
    }
    return null;
  }

  static List<GrantChange> listFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final result = <GrantChange>[];
    if (json is List && json.isNotEmpty) {
      for (final row in json) {
        final value = GrantChange.fromJson(row);
        if (value != null) {
          result.add(value);
        }
      }
    }
    return result.toList(growable: growable);
  }

  static Map<String, GrantChange> mapFromJson(dynamic json) {
    final map = <String, GrantChange>{};
    if (json is Map && json.isNotEmpty) {
      json = json.cast<String, dynamic>(); // ignore: parameter_assignments
      for (final entry in json.entries) {
        final value = GrantChange.fromJson(entry.value);
        if (value != null) {
          map[entry.key] = value;
        }
      }
    }
    return map;
  }

  // maps a json object with a list of GrantChange-objects as value to a dart map
  static Map<String, List<GrantChange>> mapListFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final map = <String, List<GrantChange>>{};
    if (json is Map && json.isNotEmpty) {
      // ignore: parameter_assignments
      json = json.cast<String, dynamic>();
      for (final entry in json.entries) {
        map[entry.key] = GrantChange.listFromJson(
          entry.value,
          growable: growable,
        );
      }
    }
    return map;
  }

  /// The list of required keys that must be present in a JSON.
  static const requiredKeys = <String>{
    'change',
    'grant_name',
    'before',
    'after',
  };
}

/// `added` has only `after`, `removed` has only `before`, `changed` has both.
enum GrantChangeChangeEnum {
  added._(r'added'),
  changed._(r'changed'),
  removed._(r'removed'),
  ;

  /// Instantiate a new enum with the provided value.
  const GrantChangeChangeEnum._(this._value);

  /// The underlying value of this enum member.
  final String _value;

  @override
  String toString() => _value;

  /// Encodes this enum as a value suitable for JSON.
  String toJson() => _value;

  /// Returns the instance of [GrantChangeChangeEnum] that was successfully decoded
  /// from the passed [value] on success, null otherwise.
  static GrantChangeChangeEnum? fromJson(dynamic value) =>
      GrantChangeChangeEnumTypeTransformer().decode(value);

  /// Returns a [List] containing instances of [GrantChangeChangeEnum]
  /// that were successfully decoded from the passed [JSON][json].
  static List<GrantChangeChangeEnum> listFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final result = <GrantChangeChangeEnum>[];
    if (json is List && json.isNotEmpty) {
      for (final row in json) {
        final value = GrantChangeChangeEnum.fromJson(row);
        if (value != null) {
          result.add(value);
        }
      }
    }
    return result.toList(growable: growable);
  }
}

/// Transformation class that can [encode] an instance of [GrantChangeChangeEnum] to String,
/// and [decode] dynamic data back to [GrantChangeChangeEnum].
class GrantChangeChangeEnumTypeTransformer {
  factory GrantChangeChangeEnumTypeTransformer() =>
      _instance ??= const GrantChangeChangeEnumTypeTransformer._();

  const GrantChangeChangeEnumTypeTransformer._();

  String encode(GrantChangeChangeEnum data) => data._value;

  /// Returns the instance of [GrantChangeChangeEnum] that was successfully decoded
  /// from the passed [data] value on success, null otherwise.
  ///
  /// If [allowNull] is true and the [dynamic value][data] cannot be decoded successfully,
  /// then null is returned. However, if [allowNull] is false and the [dynamic value][data]
  /// cannot be decoded successfully, then an [UnimplementedError] is thrown.
  ///
  /// The [allowNull] is very handy when an API changes and a new enum value is added or removed,
  /// and users are still using an old app with the old code.
  GrantChangeChangeEnum? decode(dynamic data, {bool allowNull = true}) {
    if (data is GrantChangeChangeEnum) {
      return data;
    }
    if (data != null) {
      switch (data) {
        case r'added':
          return GrantChangeChangeEnum.added;
        case r'changed':
          return GrantChangeChangeEnum.changed;
        case r'removed':
          return GrantChangeChangeEnum.removed;
        default:
          if (!allowNull) {
            throw ArgumentError('Unknown enum value to decode: $data');
          }
      }
    }
    return null;
  }

  /// The singleton instance of this transformer.
  static GrantChangeChangeEnumTypeTransformer? _instance;
}
