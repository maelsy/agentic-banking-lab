function describeRisk(decision) {
  const labels = {
    new_recipient: "новый получатель",
    regular_recipient: "регулярный получатель",
    large_amount: "сумма достигла порога при короткой истории",
    unusual_amount: "сумма от трёх обычных платежей",
    frequent: "несколько операций за пять минут",
    external: "внешний источник",
    memory: "память ассистента",
  };
  if (decision.score === null) return "Для этой операции обязательна проверка сотрудником.";
  const reasons = Object.keys(decision.factors).map(key => labels[key] || key);
  return `Оценка банка в баллах — ${decision.score}.` +
    (reasons.length ? ` Учтены следующие признаки — ${reasons.join(", ")}.` : "");
}
