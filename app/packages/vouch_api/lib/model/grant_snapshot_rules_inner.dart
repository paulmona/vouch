//
// AUTO-GENERATED FILE, DO NOT MODIFY!
//
// @dart=2.18

// ignore_for_file: unused_element, unused_import
// ignore_for_file: always_put_required_named_parameters_first
// ignore_for_file: constant_identifier_names
// ignore_for_file: lines_longer_than_80_chars

part of vouch_api;

class GrantSnapshotRulesInner {
  /// Returns a new [GrantSnapshotRulesInner] instance.
  GrantSnapshotRulesInner({
    required this.name,
    this.matches = const [],
    required this.longest,
  });

  String name;

  List<String> matches;

  /// The most the owner can allow from the phone for calls under this rule.
  GrantSnapshotRulesInnerLongestEnum longest;

  @override
  bool operator ==(Object other) =>
      identical(this, other) ||
      other is GrantSnapshotRulesInner &&
          other.name == name &&
          _deepEquality.equals(other.matches, matches) &&
          other.longest == longest;

  @override
  int get hashCode =>
      // ignore: unnecessary_parenthesis
      (name.hashCode) + (matches.hashCode) + (longest.hashCode);

  @override
  String toString() =>
      'GrantSnapshotRulesInner[name=$name, matches=$matches, longest=$longest]';

  Map<String, dynamic> toJson() {
    final json = <String, dynamic>{};
    json[r'name'] = this.name;
    json[r'matches'] = this.matches;
    json[r'longest'] = this.longest;
    return json;
  }

  /// Returns a new [GrantSnapshotRulesInner] instance and imports its values from
  /// [value] if it's a [Map], null otherwise.
  // ignore: prefer_constructors_over_static_methods
  static GrantSnapshotRulesInner? fromJson(dynamic value) {
    if (value is Map) {
      final json = value.cast<String, dynamic>();

      // Ensure that the map contains the required keys.
      // Note 1: the values aren't checked for validity beyond being non-null.
      // Note 2: this code is stripped in release mode!
      assert(() {
        assert(json.containsKey(r'name'),
            'Required key "GrantSnapshotRulesInner[name]" is missing from JSON.');
        assert(json[r'name'] != null,
            'Required key "GrantSnapshotRulesInner[name]" has a null value in JSON.');
        assert(json.containsKey(r'matches'),
            'Required key "GrantSnapshotRulesInner[matches]" is missing from JSON.');
        assert(json[r'matches'] != null,
            'Required key "GrantSnapshotRulesInner[matches]" has a null value in JSON.');
        assert(json.containsKey(r'longest'),
            'Required key "GrantSnapshotRulesInner[longest]" is missing from JSON.');
        assert(json[r'longest'] != null,
            'Required key "GrantSnapshotRulesInner[longest]" has a null value in JSON.');
        return true;
      }());

      return GrantSnapshotRulesInner(
        name: mapValueOfType<String>(json, r'name')!,
        matches: json[r'matches'] is Iterable
            ? (json[r'matches'] as Iterable)
                .cast<String>()
                .toList(growable: false)
            : const [],
        longest: GrantSnapshotRulesInnerLongestEnum.fromJson(json[r'longest'])!,
      );
    }
    return null;
  }

  static List<GrantSnapshotRulesInner> listFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final result = <GrantSnapshotRulesInner>[];
    if (json is List && json.isNotEmpty) {
      for (final row in json) {
        final value = GrantSnapshotRulesInner.fromJson(row);
        if (value != null) {
          result.add(value);
        }
      }
    }
    return result.toList(growable: growable);
  }

  static Map<String, GrantSnapshotRulesInner> mapFromJson(dynamic json) {
    final map = <String, GrantSnapshotRulesInner>{};
    if (json is Map && json.isNotEmpty) {
      json = json.cast<String, dynamic>(); // ignore: parameter_assignments
      for (final entry in json.entries) {
        final value = GrantSnapshotRulesInner.fromJson(entry.value);
        if (value != null) {
          map[entry.key] = value;
        }
      }
    }
    return map;
  }

  // maps a json object with a list of GrantSnapshotRulesInner-objects as value to a dart map
  static Map<String, List<GrantSnapshotRulesInner>> mapListFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final map = <String, List<GrantSnapshotRulesInner>>{};
    if (json is Map && json.isNotEmpty) {
      // ignore: parameter_assignments
      json = json.cast<String, dynamic>();
      for (final entry in json.entries) {
        map[entry.key] = GrantSnapshotRulesInner.listFromJson(
          entry.value,
          growable: growable,
        );
      }
    }
    return map;
  }

  /// The list of required keys that must be present in a JSON.
  static const requiredKeys = <String>{
    'name',
    'matches',
    'longest',
  };
}

/// The most the owner can allow from the phone for calls under this rule.
enum GrantSnapshotRulesInnerLongestEnum {
  once._(r'once'),
  timed._(r'timed'),
  always._(r'always'),
  ;

  /// Instantiate a new enum with the provided value.
  const GrantSnapshotRulesInnerLongestEnum._(this._value);

  /// The underlying value of this enum member.
  final String _value;

  @override
  String toString() => _value;

  /// Encodes this enum as a value suitable for JSON.
  String toJson() => _value;

  /// Returns the instance of [GrantSnapshotRulesInnerLongestEnum] that was successfully decoded
  /// from the passed [value] on success, null otherwise.
  static GrantSnapshotRulesInnerLongestEnum? fromJson(dynamic value) =>
      GrantSnapshotRulesInnerLongestEnumTypeTransformer().decode(value);

  /// Returns a [List] containing instances of [GrantSnapshotRulesInnerLongestEnum]
  /// that were successfully decoded from the passed [JSON][json].
  static List<GrantSnapshotRulesInnerLongestEnum> listFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final result = <GrantSnapshotRulesInnerLongestEnum>[];
    if (json is List && json.isNotEmpty) {
      for (final row in json) {
        final value = GrantSnapshotRulesInnerLongestEnum.fromJson(row);
        if (value != null) {
          result.add(value);
        }
      }
    }
    return result.toList(growable: growable);
  }
}

/// Transformation class that can [encode] an instance of [GrantSnapshotRulesInnerLongestEnum] to String,
/// and [decode] dynamic data back to [GrantSnapshotRulesInnerLongestEnum].
class GrantSnapshotRulesInnerLongestEnumTypeTransformer {
  factory GrantSnapshotRulesInnerLongestEnumTypeTransformer() =>
      _instance ??= const GrantSnapshotRulesInnerLongestEnumTypeTransformer._();

  const GrantSnapshotRulesInnerLongestEnumTypeTransformer._();

  String encode(GrantSnapshotRulesInnerLongestEnum data) => data._value;

  /// Returns the instance of [GrantSnapshotRulesInnerLongestEnum] that was successfully decoded
  /// from the passed [data] value on success, null otherwise.
  ///
  /// If [allowNull] is true and the [dynamic value][data] cannot be decoded successfully,
  /// then null is returned. However, if [allowNull] is false and the [dynamic value][data]
  /// cannot be decoded successfully, then an [UnimplementedError] is thrown.
  ///
  /// The [allowNull] is very handy when an API changes and a new enum value is added or removed,
  /// and users are still using an old app with the old code.
  GrantSnapshotRulesInnerLongestEnum? decode(dynamic data,
      {bool allowNull = true}) {
    if (data is GrantSnapshotRulesInnerLongestEnum) {
      return data;
    }
    if (data != null) {
      switch (data) {
        case r'once':
          return GrantSnapshotRulesInnerLongestEnum.once;
        case r'timed':
          return GrantSnapshotRulesInnerLongestEnum.timed;
        case r'always':
          return GrantSnapshotRulesInnerLongestEnum.always;
        default:
          if (!allowNull) {
            throw ArgumentError('Unknown enum value to decode: $data');
          }
      }
    }
    return null;
  }

  /// The singleton instance of this transformer.
  static GrantSnapshotRulesInnerLongestEnumTypeTransformer? _instance;
}
