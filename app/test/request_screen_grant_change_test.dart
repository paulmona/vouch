import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:vouch/dev/sample_requests.dart';
import 'package:vouch/model/decision.dart';
import 'package:vouch/screens/request/grant_change_details.dart';
import 'package:vouch/screens/request/request_screen.dart';
import 'package:vouch/theme/vouch_theme.dart';
import 'package:vouch_api/api.dart';

void main() {
  final t0 = DateTime.utc(2026, 12, 9, 15);

  Future<FakeDecider> show(WidgetTester tester, ApprovalRequest r) async {
    final d = FakeDecider(delay: Duration.zero);
    tester.view.physicalSize = const Size(1080, 2400);
    tester.view.devicePixelRatio = 2.5;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(
      MaterialApp(
        theme: VouchTheme.light(),
        home: RequestScreen(request: r, onDecide: d.call, now: () => t0),
      ),
    );
    return d;
  }

  testWidgets('a key moved to another host shows the new and the old host '
      'above the buttons', (tester) async {
    await show(tester, SampleRequests.grantChange(now: t0));
    expect(
      find.textContaining('would like approval to change the grant'),
      findsOne,
    );
    expect(find.text('Its key will be sent to'), findsOne);
    expect(find.text('movies.example.net:7878'), findsWidgets);
    expect(find.text('Instead of movies.example.com:7878'), findsOne);
    // Right above the buttons, not only somewhere in the scroll.
    final host = tester.getRect(
      find.text('Instead of movies.example.com:7878'),
    );
    final approve = tester.getRect(
      find.widgetWithText(FilledButton, 'Approve'),
    );
    expect(host.bottom, lessThanOrEqualTo(approve.top));
    expect(find.text('Key sent to (changed)'), findsOne);
  });

  testWidgets('a change to only the headers an agent may send is shown as '
      'the change', (tester) async {
    final r = SampleRequests.grantChange(now: t0, onlyForward: true);
    await show(tester, r);
    expect(GrantChangeDetails.changedFields(r.grantChange!), [
      'Headers an agent may send',
    ]);
    expect(find.text('Headers an agent may send (changed)'), findsOne);
    expect(find.text('None'), findsWidgets);
    expect(find.text('If-Match'), findsOne);
    expect(find.textContaining('Instead of'), findsNothing);
  });

  testWidgets('offers Approve and Deny only', (tester) async {
    final d = await show(tester, SampleRequests.grantChange(now: t0));
    expect(find.widgetWithText(FilledButton, 'Approve'), findsOne);
    expect(find.textContaining('Approve once'), findsNothing);
    expect(find.textContaining('Allow for'), findsNothing);
    expect(find.textContaining('Always allow'), findsNothing);
    await tester.tap(find.text('Approve'));
    await tester.pumpAndSettle();
    expect(d.decisions, [Decision.once]);
    expect(find.text('The change to movies takes effect now.'), findsOne);
  });

  testWidgets('Deny says the grant stays as it was', (tester) async {
    await show(tester, SampleRequests.grantChange(now: t0));
    await tester.tap(find.text('Deny'));
    await tester.pumpAndSettle();
    expect(find.text('The grant movies stays as it was.'), findsOne);
  });
}
