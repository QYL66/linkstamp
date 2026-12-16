package io.github.qyl66.linkstamp.project.service.impl;

import cn.hutool.core.lang.UUID;
import io.github.qyl66.linkstamp.project.toolkit.HashUtil;
import org.springframework.stereotype.Component;

@Component
public class ShortCodeGenerator {

    public String next(String originUrl) {
        return HashUtil.hashToBase62(originUrl + UUID.randomUUID());
    }
}
