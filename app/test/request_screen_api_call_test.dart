import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:vouch/dev/sample_requests.dart';
import 'package:vouch/model/decision.dart';
import 'package:vouch/screens/request/api_call_details.dart';
import 'package:vouch/screens/request/request_screen.dart';
import 'package:vouch/theme/vouch_theme.dart';
import 'package:vouch_api/api.dart';

void main() {
  final t0 = DateTime.utc(2026, 12, 9, 15);

  Widget wrap(Widget child) =>
      MaterialApp(theme: VouchTheme.light(), home: child);

  Future<FakeDecider> show(
    WidgetTester tester,
    ApprovalRequest r, {
    FakeDecider? decider,
  }) async {
    final d = decider ?? FakeDecider(delay: Duration.zero);
    tester.view.physicalSize = const Size(1080, 2400);
    tester.view.devicePixelRatio = 2.5;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(
      wrap(RequestScreen(request: r, onDecide: d.call, now: () => t0)),
    );
    return d;
  }

  testWidgets('says what the call does, where, why, and with what body', (
    tester,
  ) async {
    await show(tester, SampleRequests.apiCall(now: t0));
    expect(find.text('Scout'), findsWidgets);
    expect(find.textContaining('would like approval to call'), findsOne);
    expect(find.text('Update movie 123'), findsOne);
    expect(find.text('movies'), findsOne);
    expect(find.text('Movie library'), findsOne);
    expect(find.text('PUT /api/v3/movie/123?moveFiles=false'), findsOne);
    expect(find.text('edit'), findsOne);
    expect(
      find.textContaining('The owner asked me to fix the year.'),
      findsOne,
    );
    expect(find.text('title'), findsOne);
    expect(find.text('Heat'), findsOne);
    expect(find.text('year'), findsOne);
    expect(find.text('1995'), findsOne);
    expect(find.text('movies.example.com'), findsOne);
  });

  testWidgets('offers every approval the request allows, in its order', (
    tester,
  ) async {
    await show(tester, SampleRequests.apiCall(now: t0));
    expect(find.widgetWithText(FilledButton, 'Approve once'), findsOne);
    expect(find.widgetWithText(FilledButton, 'Allow for 1 hour'), findsOne);
    expect(find.widgetWithText(FilledButton, 'Always allow'), findsOne);
    expect(find.widgetWithText(OutlinedButton, 'Deny'), findsOne);
    final once = tester.getTopLeft(find.text('Approve once')).dy;
    final hour = tester.getTopLeft(find.text('Allow for 1 hour')).dy;
    final always = tester.getTopLeft(find.text('Always allow')).dy;
    expect(once < hour && hour < always, isTrue);
    // Said before either is chosen: they cover later calls too.
    expect(
      find.text(
        '"Allow for 1 hour" and "Always allow" also allow later calls by '
        'Scout to movies that match this rule: PUT /api/v3/movie/*',
      ),
      findsOne,
    );
  });

  testWidgets('a rule that allows only once shows no 1 hour or Always', (
    tester,
  ) async {
    await show(
      tester,
      SampleRequests.apiCall(
        now: t0,
        allowed: const [
          ApprovalRequestAllowedDecisionsEnum.once,
          ApprovalRequestAllowedDecisionsEnum.deny,
        ],
      ),
    );
    expect(find.widgetWithText(FilledButton, 'Approve once'), findsOne);
    expect(find.textContaining('Allow for'), findsNothing);
    expect(find.textContaining('Always allow'), findsNothing);
    expect(find.widgetWithText(OutlinedButton, 'Deny'), findsOne);
  });

  testWidgets('Allow for 1 hour passes on timed and says what it allows', (
    tester,
  ) async {
    final d = await show(tester, SampleRequests.apiCall(now: t0));
    await tester.tap(find.text('Allow for 1 hour'));
    await tester.pumpAndSettle();
    expect(d.decisions, [Decision.timed]);
    expect(find.text('Allowed for 1 hour'), findsOne);
    expect(
      find.text(
        'Scout can make this call, and later calls to movies under the same '
        'rule, for 1 hour without asking.',
      ),
      findsOne,
    );
  });

  testWidgets('a request decided timed on this phone opens on its outcome', (
    tester,
  ) async {
    await show(
      tester,
      SampleRequests.apiCall(
        now: t0,
        state: ApprovalRequestStateEnum.timed,
        decidedBy: ApprovalRequestDecidedByEnum.thisDevice,
      ),
    );
    expect(find.text('Allowed for 1 hour'), findsOne);
  });

  testWidgets('the raw request is one tap away', (tester) async {
    await show(tester, SampleRequests.apiCall(now: t0));
    await tester.ensureVisible(find.text('Raw request'));
    await tester.tap(find.text('Raw request'));
    await tester.pumpAndSettle();
    expect(find.text('{"title":"Heat","year":1995}'), findsOne);
    expect(find.text('application/json, 31 bytes'), findsOne);
    expect(find.text(RawRequestScreen.truncatedMark), findsNothing);
  });

  testWidgets('a cut-off body is marked in the raw view and on the card', (
    tester,
  ) async {
    await show(tester, SampleRequests.apiCall(now: t0, rawTruncated: true));
    expect(
      find.text('More fields than shown here. See the raw request.'),
      findsOne,
    );
    await tester.ensureVisible(find.text('Raw request'));
    await tester.tap(find.text('Raw request'));
    await tester.pumpAndSettle();
    expect(find.text(RawRequestScreen.truncatedMark), findsOne);
    expect(find.text('… body continues, 20000 bytes in all'), findsOne);
  });

  testWidgets('a binary body shows its type and size only', (tester) async {
    await show(tester, SampleRequests.apiCall(now: t0, binary: true));
    await tester.ensureVisible(find.text('Raw request'));
    await tester.tap(find.text('Raw request'));
    await tester.pumpAndSettle();
    expect(find.text('application/octet-stream, 31 bytes'), findsOne);
    expect(find.text('Binary body: not shown.'), findsOne);
    expect(find.byType(SelectableText), findsNothing);
  });
}
