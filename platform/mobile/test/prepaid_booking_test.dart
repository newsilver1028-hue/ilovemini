import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:ilovemini/api_client.dart';
import 'package:ilovemini/main.dart';

class BookingApi extends ApiClient {
  bool hold = true;
  @override
  Future<List<Map<String, dynamic>>> list(String path) async => [
        {
          'id': 1,
          'status': 'confirmed',
          'status_label': '예약 확정',
          'service_type': '오일 교환',
          'scheduled_at': DateTime.now().toIso8601String(),
          'can_manage': true,
          'partner_name': 'QA',
          'can_verify_records': true,
          'vehicle_plate_number': 'QA1',
          'prepaid': {
            'state': hold ? '정산 보류' : '작업 대기',
            'can_complete': !hold,
            'settlement_krw': 66000
          }
        }
      ];
}

void main() {
  testWidgets('예약 목록은 보류 중 완료를 막고 앱 복귀 시 다시 조회한다', (tester) async {
    final api = BookingApi();
    await tester.pumpWidget(
        MaterialApp(home: Scaffold(body: BookingListSection(api: api))));
    await tester.pumpAndSettle();
    expect(find.textContaining('정산 보류'), findsOneWidget);
    expect(find.text('작업 완료 처리'), findsNothing);
    api.hold = false;
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await tester.pumpAndSettle();
    expect(find.text('작업 완료 처리'), findsOneWidget);
  });
  testWidgets('업체 캘린더의 보류 건은 완료할 수 없다', (tester) async {
    await tester.pumpWidget(
        MaterialApp(home: PartnerBookingCalendarPage(api: BookingApi())));
    await tester.pumpAndSettle();
    expect(find.textContaining('정산 보류'), findsWidgets);
    expect(find.text('작업 완료'), findsNothing);
  });
}
