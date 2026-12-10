type IngestErrorDescription = {
  message: string;
  technicalDetail?: string;
  requiresConfiguration?: boolean;
};

export function describeIngestError(error: string | null | undefined): IngestErrorDescription | null {
  const detail = error?.trim();
  if (!detail) return null;

  if (/^(provider_connection_|provider_capability_|provider_credential|provider_credentials_|embedding_connection_not_configured|embedding_model_unavailable|embedding_price_not_approved|model_pricing_not_configured)/.test(detail)) {
    return {
      message: "模型连接或配置不可用，资料尚未处理成功。请平台管理员修复配置并通过连接检测后，再重新解析。",
      technicalDetail: detail,
      requiresConfiguration: true,
    };
  }

  if (/failed to open stream|no objects found|filedataerror/i.test(detail)) {
    return {
      message: "文件无法读取或格式已损坏，请检查文件后重新上传。",
      technicalDetail: detail,
    };
  }
  if (/password|encrypted|加密|密码/.test(detail)) {
    return {
      message: "文件受密码保护，移除密码后再重新上传。",
      technicalDetail: detail,
    };
  }
  if (detail.startsWith("vision_required")) {
    return {
      message: "图片没有识别出文字，未建立索引。请管理员启用视觉增强后重新解析，或上传包含文字的文档。",
      technicalDetail: detail,
    };
  }
  if (/unsupported|not supported|不支持/.test(detail)) {
    return {
      message: "当前文件内容或格式不受支持，请转换格式后重试。",
      technicalDetail: detail,
    };
  }
  if (/[一-鿿]/.test(detail)) return { message: detail };

  return {
    message: "文档处理失败，原因尚未确认。请查看技术详情或联系管理员排查后重试。",
    technicalDetail: detail,
  };
}
