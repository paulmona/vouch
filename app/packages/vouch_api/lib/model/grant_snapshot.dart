//
// AUTO-GENERATED FILE, DO NOT MODIFY!
//
// @dart=2.18

// ignore_for_file: unused_element, unused_import
// ignore_for_file: always_put_required_named_parameters_first
// ignore_for_file: constant_identifier_names
// ignore_for_file: lines_longer_than_80_chars

part of vouch_api;

class GrantSnapshot {
  /// Returns a new [GrantSnapshot] instance.
  GrantSnapshot({
    required this.description,
    required this.upstream,
    required this.upstreamHost,
    required this.secretRef,
    required this.auth,
    this.agents = const [],
    this.forward = const [],
    this.rules = const [],
  });

  String? description;

  /// The address calls are sent to, as it was typed.
  String upstream;

  /// Written by the server from `upstream`: the host in ASCII (an internationalised name in its xn-- form, so a lookalike name cannot pass for another), with the port when it is not the scheme's own.
  String upstreamHost;

  /// Where the key is read from. A reference, never the key.
  String secretRef;

  /// How the key is sent.
  String auth;

  /// The agents that may use the grant.
  List<String> agents;

  /// The names of the request headers an agent may send through to the API, beyond the few every grant allows. Empty for none. Show a change to it: a header can change what a call does.
  List<String> forward;

  List<GrantSnapshotRulesInner> rules;

  @override
  bool operator ==(Object other) =>
      identical(this, other) ||
      other is GrantSnapshot &&
          other.description == description &&
          other.upstream == upstream &&
          other.upstreamHost == upstreamHost &&
          other.secretRef == secretRef &&
          other.auth == auth &&
          _deepEquality.equals(other.agents, agents) &&
          _deepEquality.equals(other.forward, forward) &&
          _deepEquality.equals(other.rules, rules);

  @override
  int get hashCode =>
      // ignore: unnecessary_parenthesis
      (description == null ? 0 : description!.hashCode) +
      (upstream.hashCode) +
      (upstreamHost.hashCode) +
      (secretRef.hashCode) +
      (auth.hashCode) +
      (agents.hashCode) +
      (forward.hashCode) +
      (rules.hashCode);

  @override
  String toString() =>
      'GrantSnapshot[description=$description, upstream=$upstream, upstreamHost=$upstreamHost, secretRef=$secretRef, auth=$auth, agents=$agents, forward=$forward, rules=$rules]';

  Map<String, dynamic> toJson() {
    final json = <String, dynamic>{};
    if (this.description != null) {
      json[r'description'] = this.description;
    } else {
      json[r'description'] = null;
    }
    json[r'upstream'] = this.upstream;
    json[r'upstream_host'] = this.upstreamHost;
    json[r'secret_ref'] = this.secretRef;
    json[r'auth'] = this.auth;
    json[r'agents'] = this.agents;
    json[r'forward'] = this.forward;
    json[r'rules'] = this.rules;
    return json;
  }

  /// Returns a new [GrantSnapshot] instance and imports its values from
  /// [value] if it's a [Map], null otherwise.
  // ignore: prefer_constructors_over_static_methods
  static GrantSnapshot? fromJson(dynamic value) {
    if (value is Map) {
      final json = value.cast<String, dynamic>();

      // Ensure that the map contains the required keys.
      // Note 1: the values aren't checked for validity beyond being non-null.
      // Note 2: this code is stripped in release mode!
      assert(() {
        assert(json.containsKey(r'description'),
            'Required key "GrantSnapshot[description]" is missing from JSON.');
        assert(json.containsKey(r'upstream'),
            'Required key "GrantSnapshot[upstream]" is missing from JSON.');
        assert(json[r'upstream'] != null,
            'Required key "GrantSnapshot[upstream]" has a null value in JSON.');
        assert(json.containsKey(r'upstream_host'),
            'Required key "GrantSnapshot[upstream_host]" is missing from JSON.');
        assert(json[r'upstream_host'] != null,
            'Required key "GrantSnapshot[upstream_host]" has a null value in JSON.');
        assert(json.containsKey(r'secret_ref'),
            'Required key "GrantSnapshot[secret_ref]" is missing from JSON.');
        assert(json[r'secret_ref'] != null,
            'Required key "GrantSnapshot[secret_ref]" has a null value in JSON.');
        assert(json.containsKey(r'auth'),
            'Required key "GrantSnapshot[auth]" is missing from JSON.');
        assert(json[r'auth'] != null,
            'Required key "GrantSnapshot[auth]" has a null value in JSON.');
        assert(json.containsKey(r'agents'),
            'Required key "GrantSnapshot[agents]" is missing from JSON.');
        assert(json[r'agents'] != null,
            'Required key "GrantSnapshot[agents]" has a null value in JSON.');
        assert(json.containsKey(r'forward'),
            'Required key "GrantSnapshot[forward]" is missing from JSON.');
        assert(json[r'forward'] != null,
            'Required key "GrantSnapshot[forward]" has a null value in JSON.');
        assert(json.containsKey(r'rules'),
            'Required key "GrantSnapshot[rules]" is missing from JSON.');
        assert(json[r'rules'] != null,
            'Required key "GrantSnapshot[rules]" has a null value in JSON.');
        return true;
      }());

      return GrantSnapshot(
        description: mapValueOfType<String>(json, r'description'),
        upstream: mapValueOfType<String>(json, r'upstream')!,
        upstreamHost: mapValueOfType<String>(json, r'upstream_host')!,
        secretRef: mapValueOfType<String>(json, r'secret_ref')!,
        auth: mapValueOfType<String>(json, r'auth')!,
        agents: json[r'agents'] is Iterable
            ? (json[r'agents'] as Iterable)
                .cast<String>()
                .toList(growable: false)
            : const [],
        forward: json[r'forward'] is Iterable
            ? (json[r'forward'] as Iterable)
                .cast<String>()
                .toList(growable: false)
            : const [],
        rules: GrantSnapshotRulesInner.listFromJson(json[r'rules']),
      );
    }
    return null;
  }

  static List<GrantSnapshot> listFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final result = <GrantSnapshot>[];
    if (json is List && json.isNotEmpty) {
      for (final row in json) {
        final value = GrantSnapshot.fromJson(row);
        if (value != null) {
          result.add(value);
        }
      }
    }
    return result.toList(growable: growable);
  }

  static Map<String, GrantSnapshot> mapFromJson(dynamic json) {
    final map = <String, GrantSnapshot>{};
    if (json is Map && json.isNotEmpty) {
      json = json.cast<String, dynamic>(); // ignore: parameter_assignments
      for (final entry in json.entries) {
        final value = GrantSnapshot.fromJson(entry.value);
        if (value != null) {
          map[entry.key] = value;
        }
      }
    }
    return map;
  }

  // maps a json object with a list of GrantSnapshot-objects as value to a dart map
  static Map<String, List<GrantSnapshot>> mapListFromJson(
    dynamic json, {
    bool growable = false,
  }) {
    final map = <String, List<GrantSnapshot>>{};
    if (json is Map && json.isNotEmpty) {
      // ignore: parameter_assignments
      json = json.cast<String, dynamic>();
      for (final entry in json.entries) {
        map[entry.key] = GrantSnapshot.listFromJson(
          entry.value,
          growable: growable,
        );
      }
    }
    return map;
  }

  /// The list of required keys that must be present in a JSON.
  static const requiredKeys = <String>{
    'description',
    'upstream',
    'upstream_host',
    'secret_ref',
    'auth',
    'agents',
    'forward',
    'rules',
  };
}
