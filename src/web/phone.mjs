const PHONE_FORMAT = /^\+?[0-9\s().-]+$/;
const PHONE_ERROR = "Enter a US number with 10 digits, or an international number with its country code.";

function phoneDigits(value) {
  const phone = value.trim();
  if (!PHONE_FORMAT.test(phone)) throw new Error(PHONE_ERROR);
  return { digits: phone.replace(/[^0-9]/g, ""), international: phone.startsWith("+") };
}

export function normalizeOriginalPhone(value) {
  if (!value.trim()) return "";
  const { digits } = phoneDigits(value);
  if (digits.length < 7 || digits.length > 15) {
    throw new Error("Enter the original number as saved, with 7 to 15 digits.");
  }
  return digits;
}

export function normalizeCallerPhone(value, originalPhone = "") {
  const { digits, international } = phoneDigits(value);
  if (originalPhone && digits === originalPhone) return originalPhone;
  if (!international && digits.length === 10 && /^[2-9]/.test(digits)) return `1${digits}`;
  if (
    digits.length < 7 || digits.length > 15 || digits.startsWith("0") ||
    (!international && digits.length < 11)
  ) {
    throw new Error(PHONE_ERROR);
  }
  return digits;
}
