"use client";

import { Textarea } from "@/components/ui/input";
import type { RedactionAllowlist } from "@/lib/api/types";

export const EMPTY_ALLOWLIST: RedactionAllowlist = {
  email_domains: [],
  ip_cidrs: [],
  phone_numbers: [],
  service_accounts: [],
};

const FIELDS: Array<{ key: keyof RedactionAllowlist; label: string; placeholder: string; hint: string }> = [
  { key: "email_domains", label: "公司邮箱域名", placeholder: "corp.example.com", hint: "含子域名，例如 hk.corp.example.com。" },
  { key: "ip_cidrs", label: "内网网段（IPv4）", placeholder: "10.0.0.0/8", hint: "单个地址写成 10.20.30.40/32。" },
  { key: "phone_numbers", label: "服务电话", placeholder: "13800138000", hint: "值班手机、服务热线；个人手机不要填。" },
  { key: "service_accounts", label: "服务账号", placeholder: "print_admin01", hint: "“账号：”后面的共享账号名。" },
];

export function withAllowlistDefaults(value: Partial<RedactionAllowlist> | null | undefined): RedactionAllowlist {
  return { ...EMPTY_ALLOWLIST, ...(value ?? {}) };
}

/** Entries as sent to the API: trimmed, blanks dropped (the textareas keep them while typing). */
export function cleanAllowlist(value: RedactionAllowlist): RedactionAllowlist {
  return Object.fromEntries(
    FIELDS.map(({ key }) => [key, value[key].map((item) => item.trim()).filter(Boolean)]),
  ) as RedactionAllowlist;
}

export function RedactionAllowlistFields({
  value,
  onChange,
  disabled = false,
  idPrefix,
}: {
  value: RedactionAllowlist;
  onChange: (value: RedactionAllowlist) => void;
  disabled?: boolean;
  idPrefix: string;
}) {
  return (
    <div className="grid gap-4 md:grid-cols-2">
      {FIELDS.map(({ key, label, placeholder, hint }) => (
        <Textarea
          key={key}
          id={`${idPrefix}-${key}`}
          label={label}
          placeholder={placeholder}
          helperText={`每行一项。${hint}`}
          disabled={disabled}
          value={value[key].join("\n")}
          onChange={(event) => onChange({ ...value, [key]: event.target.value.split("\n") })}
          className="min-h-[72px] font-mono text-xs"
        />
      ))}
    </div>
  );
}
