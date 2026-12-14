document.addEventListener('DOMContentLoaded', () => {
  const inputs = ['price','labor','filters'].map(name => document.getElementById('id_' + name));
  if (inputs.some(el => !el)) return;
  const result = document.createElement('p');
  result.setAttribute('role','status');
  result.style.cssText='font-size:16px;line-height:1.6;padding:12px;border-left:4px solid var(--primary);';
  inputs[2].closest('.form-row').after(result);
  const update = () => {
    const [price,labor,filters] = inputs.map(el => el.valueAsNumber);
    const total = labor + filters;
    const won = n => n.toLocaleString('ko-KR') + '원';
    const over = total > price;
    result.textContent = [price,labor,filters].every(n => Number.isInteger(n) && n >= 0)
      ? '정산 예정액 ' + won(total) + ' · ' + (over ? '고객 결제액보다 ' + won(total-price) + ' 큽니다.' : '정산 후 잔액 ' + won(price-total) + ' (자재 원가·수수료 등 차감 전)')
      : '공임과 필터비를 입력하면 정산 예정액을 계산합니다.';
    result.style.borderColor = over ? 'var(--error-fg)' : 'var(--primary)';
    inputs[0].setCustomValidity(over ? '정산 예정액이 고객 결제액보다 큽니다.' : '');
  };
  inputs.forEach(el => el.addEventListener('input',update));
  update();
});
