/*
 * Licensed to the Apache Software Foundation (ASF) under one or more
 * contributor license agreements.  See the NOTICE file distributed with
 * this work for additional information regarding copyright ownership.
 * The ASF licenses this file to You under the Apache License, Version 2.0
 * (the "License"); you may not use this file except in compliance with
 * the License.  You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

package io.github.qyl66.linkstamp.project.service.impl;

/* LinkStamp changes: validate custom short codes, isolate each batch item in a transaction, and publish visits to Redis Stream. */

import cn.hutool.core.bean.BeanUtil;
import cn.hutool.core.lang.UUID;
import cn.hutool.core.util.StrUtil;
import com.alibaba.fastjson2.JSON;
import com.baomidou.mybatisplus.core.conditions.query.LambdaQueryWrapper;
import com.baomidou.mybatisplus.core.conditions.query.QueryWrapper;
import com.baomidou.mybatisplus.core.conditions.update.LambdaUpdateWrapper;
import com.baomidou.mybatisplus.core.metadata.IPage;
import com.baomidou.mybatisplus.core.toolkit.Wrappers;
import com.baomidou.mybatisplus.spring.service.impl.ServiceImpl;
import io.github.qyl66.linkstamp.project.common.convention.exception.ClientException;
import io.github.qyl66.linkstamp.project.common.convention.exception.ServiceException;
import io.github.qyl66.linkstamp.project.common.enums.VailDateTypeEnum;
import io.github.qyl66.linkstamp.project.config.GotoDomainWhiteListConfiguration;
import io.github.qyl66.linkstamp.project.dao.entity.ShortLinkDO;
import io.github.qyl66.linkstamp.project.dao.entity.ShortLinkGotoDO;
import io.github.qyl66.linkstamp.project.dao.mapper.ShortLinkGotoMapper;
import io.github.qyl66.linkstamp.project.dao.mapper.ShortLinkMapper;
import io.github.qyl66.linkstamp.project.dto.biz.ShortLinkStatsRecordDTO;
import io.github.qyl66.linkstamp.project.dto.req.ShortLinkBatchCreateReqDTO;
import io.github.qyl66.linkstamp.project.dto.req.ShortLinkCreateReqDTO;
import io.github.qyl66.linkstamp.project.dto.req.ShortLinkPageReqDTO;
import io.github.qyl66.linkstamp.project.dto.req.ShortLinkUpdateReqDTO;
import io.github.qyl66.linkstamp.project.dto.resp.ShortLinkBaseInfoRespDTO;
import io.github.qyl66.linkstamp.project.dto.resp.ShortLinkBatchCreateRespDTO;
import io.github.qyl66.linkstamp.project.dto.resp.ShortLinkCreateRespDTO;
import io.github.qyl66.linkstamp.project.dto.resp.ShortLinkGroupCountQueryRespDTO;
import io.github.qyl66.linkstamp.project.dto.resp.ShortLinkPageRespDTO;
import io.github.qyl66.linkstamp.project.mq.producer.ShortLinkStatsSaveProducer;
import io.github.qyl66.linkstamp.project.service.ShortLinkService;
import io.github.qyl66.linkstamp.project.toolkit.LinkUtil;
import jakarta.servlet.ServletRequest;
import jakarta.servlet.ServletResponse;
import jakarta.servlet.http.Cookie;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import lombok.RequiredArgsConstructor;
import lombok.SneakyThrows;
import lombok.extern.slf4j.Slf4j;
import org.redisson.api.RBloomFilter;
import org.redisson.api.RLock;
import org.redisson.api.RReadWriteLock;
import org.redisson.api.RedissonClient;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.transaction.support.TransactionTemplate;

import java.sql.SQLException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Date;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.Set;
import java.util.concurrent.TimeUnit;
import java.util.regex.Pattern;

import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.GOTO_IS_NULL_SHORT_LINK_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.GOTO_SHORT_LINK_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.LOCK_GID_UPDATE_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.LOCK_GOTO_SHORT_LINK_KEY;
import static io.github.qyl66.linkstamp.project.common.constant.RedisKeyConstant.SHORT_LINK_CREATE_LOCK_KEY;

/**
 * 短链接接口实现层
 */
@Slf4j
@Service
@RequiredArgsConstructor
public class ShortLinkServiceImpl extends ServiceImpl<ShortLinkMapper, ShortLinkDO> implements ShortLinkService {

    private static final Pattern CUSTOM_CODE_PATTERN = Pattern.compile("[a-z][a-z0-9]{2,7}");
    private static final Pattern AUTO_CODE_PATTERN = Pattern.compile("[a-zA-Z0-9]{1,8}");
    private static final Set<String> RESERVED_CODES = Set.of("api", "page", "actuator", "error");
    private static final int MAX_AUTO_CANDIDATES = 11;

    private final RBloomFilter<String> shortUriCreateCachePenetrationBloomFilter;
    private final ShortLinkGotoMapper shortLinkGotoMapper;
    private final StringRedisTemplate stringRedisTemplate;
    private final RedissonClient redissonClient;
    private final ShortLinkStatsSaveProducer shortLinkStatsSaveProducer;
    private final PlatformTransactionManager transactionManager;
    private final GotoDomainWhiteListConfiguration gotoDomainWhiteListConfiguration;
    private final RedirectCacheCoordinator redirectCache;
    private final BloomNegativeLookupBudget bloomNegativeLookupBudget;
    private final ShortCodeGenerator shortCodeGenerator;

    @Value("${short-link.domain.default}")
    private String createShortLinkDefaultDomain;

    @Override
    public ShortLinkCreateRespDTO createShortLink(ShortLinkCreateReqDTO requestParam) {
        verificationWhitelist(requestParam.getOriginUrl());
        String customCode = StrUtil.trimToNull(requestParam.getCustomCode());
        if (customCode != null && (!CUSTOM_CODE_PATTERN.matcher(customCode).matches() || RESERVED_CODES.contains(customCode))) {
            throw new ClientException("短码须为 3–8 位小写字母或数字，以字母开头，且不能使用系统保留字");
        }
        return createWithCandidates(requestParam, customCode, false);
    }

    @Override
    public ShortLinkCreateRespDTO createShortLinkByLock(ShortLinkCreateReqDTO requestParam) {
        if (StrUtil.isNotBlank(requestParam.getCustomCode())) {
            throw new ClientException("自定义短码请使用单条创建接口");
        }
        verificationWhitelist(requestParam.getOriginUrl());
        return createWithCandidates(requestParam, null, true);
    }

    private ShortLinkCreateRespDTO createWithCandidates(ShortLinkCreateReqDTO requestParam, String customCode,
                                                       boolean useGlobalLock) {
        TransactionTemplate attempt = new TransactionTemplate(transactionManager);
        attempt.setPropagationBehavior(TransactionDefinition.PROPAGATION_REQUIRES_NEW);
        for (int i = 0; i < MAX_AUTO_CANDIDATES; i++) {
            String suffix = customCode == null ? shortCodeGenerator.next(requestParam.getOriginUrl()) : customCode;
            String fullShortUrl = createShortLinkDefaultDomain + "/" + suffix;
            if (customCode == null && (!AUTO_CODE_PATTERN.matcher(suffix).matches() || RESERVED_CODES.contains(suffix)
                    || (!useGlobalLock && shortUriCreateCachePenetrationBloomFilter.contains(fullShortUrl)))) {
                continue;
            }
            try {
                return attempt.execute(status -> {
                    if (useGlobalLock) {
                        RedirectCacheCoordinator.holdUntilCompletion(redissonClient.getLock(SHORT_LINK_CREATE_LOCK_KEY));
                    }
                    return writeShortLink(requestParam, suffix, fullShortUrl);
                });
            } catch (ShortCodeConflict ex) {
                if (customCode != null) {
                    throw new ClientException("该短码已被占用，请换一个");
                }
            }
        }
        throw new ServiceException("短链接频繁生成，请稍后再试");
    }

    private ShortLinkCreateRespDTO writeShortLink(ShortLinkCreateReqDTO requestParam, String suffix, String fullShortUrl) {
        ShortLinkDO shortLinkDO = ShortLinkDO.builder()
                .domain(createShortLinkDefaultDomain)
                .originUrl(requestParam.getOriginUrl())
                .gid(requestParam.getGid())
                .createdType(requestParam.getCreatedType())
                .validDateType(requestParam.getValidDateType())
                .validDate(requestParam.getValidDate())
                .describe(requestParam.getDescribe())
                .shortUri(suffix)
                .enableStatus(0)
                .totalPv(0)
                .totalUv(0)
                .totalUip(0)
                .delTime(0L)
                .fullShortUrl(fullShortUrl)
                .build();
        ShortLinkGotoDO linkGotoDO = ShortLinkGotoDO.builder()
                .fullShortUrl(fullShortUrl)
                .gid(requestParam.getGid())
                .build();
        redirectCache.lockForChange(fullShortUrl);
        try {
            baseMapper.insert(shortLinkDO);
        } catch (DuplicateKeyException ex) {
            throw classifyCreateDuplicate(ex, "idx_unique_full-short-url");
        }
        try {
            shortLinkGotoMapper.insert(linkGotoDO);
        } catch (DuplicateKeyException ex) {
            throw classifyCreateDuplicate(ex, "idx_full_short_url");
        }
        // The Bloom filter can tolerate a false positive if the transaction rolls back.
        shortUriCreateCachePenetrationBloomFilter.add(fullShortUrl);
        redirectCache.invalidate(fullShortUrl);
        return ShortLinkCreateRespDTO.builder()
                .fullShortUrl("http://" + shortLinkDO.getFullShortUrl())
                .originUrl(requestParam.getOriginUrl())
                .gid(requestParam.getGid())
                .build();
    }

    private static RuntimeException classifyCreateDuplicate(DuplicateKeyException exception, String index) {
        // MySQL reports either 'index' or 'table.index'; parent exceptions also contain the SQL text.
        Pattern key = Pattern.compile("'(?:(?:[a-zA-Z0-9_]+)\\.)?" + Pattern.quote(index) + "'$");
        for (Throwable cause = exception.getCause(); cause != null; cause = cause.getCause()) {
            if (cause instanceof SQLException sql && sql.getErrorCode() == 1062
                    && sql.getMessage() != null && key.matcher(sql.getMessage()).find()) {
                return new ShortCodeConflict(exception);
            }
        }
        return exception;
    }

    private static class ShortCodeConflict extends RuntimeException {
        private ShortCodeConflict(DuplicateKeyException cause) {
            super(cause);
        }
    }

    @Override
    public ShortLinkBatchCreateRespDTO batchCreateShortLink(ShortLinkBatchCreateReqDTO requestParam) {
        List<String> originUrls = requestParam.getOriginUrls();
        List<String> describes = requestParam.getDescribes();
        if (originUrls == null || describes == null || originUrls.size() != describes.size()) {
            throw new ClientException("链接和描述的数量必须一致");
        }
        List<ShortLinkBaseInfoRespDTO> result = new ArrayList<>();
        for (int i = 0; i < originUrls.size(); i++) {
            ShortLinkCreateReqDTO shortLinkCreateReqDTO = BeanUtil.toBean(requestParam, ShortLinkCreateReqDTO.class);
            shortLinkCreateReqDTO.setOriginUrl(originUrls.get(i));
            shortLinkCreateReqDTO.setDescribe(describes.get(i));
            try {
                ShortLinkCreateRespDTO shortLink = createShortLink(shortLinkCreateReqDTO);
                ShortLinkBaseInfoRespDTO linkBaseInfoRespDTO = ShortLinkBaseInfoRespDTO.builder()
                        .fullShortUrl(shortLink.getFullShortUrl())
                        .originUrl(shortLink.getOriginUrl())
                        .describe(describes.get(i))
                        .build();
                result.add(linkBaseInfoRespDTO);
            } catch (RuntimeException ex) {
                log.warn("批量创建短链接失败，行号 {}，错误类型 {}", i + 1, ex.getClass().getSimpleName());
            }
        }
        return ShortLinkBatchCreateRespDTO.builder()
                .total(result.size())
                .baseLinkInfos(result)
                .build();
    }

    @Transactional(rollbackFor = Exception.class)
    @Override
    public void updateShortLink(ShortLinkUpdateReqDTO requestParam) {
        verificationWhitelist(requestParam.getOriginUrl());
        redirectCache.lockForChange(requestParam.getFullShortUrl());
        LambdaQueryWrapper<ShortLinkDO> queryWrapper = Wrappers.lambdaQuery(ShortLinkDO.class)
                .eq(ShortLinkDO::getGid, requestParam.getOriginGid())
                .eq(ShortLinkDO::getFullShortUrl, requestParam.getFullShortUrl())
                .eq(ShortLinkDO::getDelFlag, 0)
                .eq(ShortLinkDO::getEnableStatus, 0);
        boolean movingGroup = !Objects.equals(requestParam.getOriginGid(), requestParam.getGid());
        if (movingGroup) {
            RReadWriteLock readWriteLock = redissonClient.getReadWriteLock(
                    String.format(LOCK_GID_UPDATE_KEY, requestParam.getFullShortUrl()));
            RedirectCacheCoordinator.holdUntilCompletion(readWriteLock.writeLock());
            queryWrapper.last("FOR UPDATE");
        }
        ShortLinkDO hasShortLinkDO = baseMapper.selectOne(queryWrapper);
        if (hasShortLinkDO == null) {
            throw new ClientException("短链接记录不存在");
        }
        if (!movingGroup) {
            LambdaUpdateWrapper<ShortLinkDO> updateWrapper = Wrappers.lambdaUpdate(ShortLinkDO.class)
                    .eq(ShortLinkDO::getFullShortUrl, requestParam.getFullShortUrl())
                    .eq(ShortLinkDO::getGid, requestParam.getGid())
                    .eq(ShortLinkDO::getDelFlag, 0)
                    .eq(ShortLinkDO::getEnableStatus, 0)
                    .set(Objects.equals(requestParam.getValidDateType(), VailDateTypeEnum.PERMANENT.getType()), ShortLinkDO::getValidDate, null)
                    .set(!Objects.equals(requestParam.getOriginUrl(), hasShortLinkDO.getOriginUrl()), ShortLinkDO::getFavicon, null);
            ShortLinkDO shortLinkDO = ShortLinkDO.builder()
                    .domain(hasShortLinkDO.getDomain())
                    .shortUri(hasShortLinkDO.getShortUri())
                    .createdType(hasShortLinkDO.getCreatedType())
                    .gid(requestParam.getGid())
                    .originUrl(requestParam.getOriginUrl())
                    .describe(requestParam.getDescribe())
                    .validDateType(requestParam.getValidDateType())
                    .validDate(requestParam.getValidDate())
                    .build();
            baseMapper.update(shortLinkDO, updateWrapper);
        } else {
            LambdaUpdateWrapper<ShortLinkDO> linkUpdateWrapper = Wrappers.lambdaUpdate(ShortLinkDO.class)
                    .eq(ShortLinkDO::getFullShortUrl, requestParam.getFullShortUrl())
                    .eq(ShortLinkDO::getGid, hasShortLinkDO.getGid())
                    .eq(ShortLinkDO::getDelFlag, 0)
                    .eq(ShortLinkDO::getDelTime, 0L)
                    .eq(ShortLinkDO::getEnableStatus, 0);
            ShortLinkDO delShortLinkDO = ShortLinkDO.builder()
                    .delTime(System.currentTimeMillis())
                    .build();
            delShortLinkDO.setDelFlag(1);
            baseMapper.update(delShortLinkDO, linkUpdateWrapper);
            ShortLinkDO shortLinkDO = ShortLinkDO.builder()
                    .domain(createShortLinkDefaultDomain)
                    .originUrl(requestParam.getOriginUrl())
                    .gid(requestParam.getGid())
                    .createdType(hasShortLinkDO.getCreatedType())
                    .validDateType(requestParam.getValidDateType())
                    .validDate(requestParam.getValidDate())
                    .describe(requestParam.getDescribe())
                    .shortUri(hasShortLinkDO.getShortUri())
                    .enableStatus(hasShortLinkDO.getEnableStatus())
                    .totalPv(hasShortLinkDO.getTotalPv())
                    .totalUv(hasShortLinkDO.getTotalUv())
                    .totalUip(hasShortLinkDO.getTotalUip())
                    .fullShortUrl(hasShortLinkDO.getFullShortUrl())
                    .favicon(Objects.equals(requestParam.getOriginUrl(), hasShortLinkDO.getOriginUrl()) ? hasShortLinkDO.getFavicon() : null)
                    .delTime(0L)
                    .build();
            baseMapper.insert(shortLinkDO);
            LambdaQueryWrapper<ShortLinkGotoDO> linkGotoQueryWrapper = Wrappers.lambdaQuery(ShortLinkGotoDO.class)
                    .eq(ShortLinkGotoDO::getFullShortUrl, requestParam.getFullShortUrl())
                    .eq(ShortLinkGotoDO::getGid, hasShortLinkDO.getGid());
            ShortLinkGotoDO shortLinkGotoDO = shortLinkGotoMapper.selectOne(linkGotoQueryWrapper);
            shortLinkGotoMapper.delete(linkGotoQueryWrapper);
            shortLinkGotoDO.setGid(requestParam.getGid());
            shortLinkGotoMapper.insert(shortLinkGotoDO);
        }
        if (movingGroup || !Objects.equals(hasShortLinkDO.getValidDateType(), requestParam.getValidDateType())
                || !Objects.equals(hasShortLinkDO.getValidDate(), requestParam.getValidDate())
                || !Objects.equals(hasShortLinkDO.getOriginUrl(), requestParam.getOriginUrl())) {
            redirectCache.invalidate(requestParam.getFullShortUrl());
        }
    }

    @Override
    public IPage<ShortLinkPageRespDTO> pageShortLink(ShortLinkPageReqDTO requestParam) {
        IPage<ShortLinkDO> resultPage = baseMapper.pageLink(requestParam);
        return resultPage.convert(each -> {
            ShortLinkPageRespDTO result = BeanUtil.toBean(each, ShortLinkPageRespDTO.class);
            result.setDomain("http://" + result.getDomain());
            return result;
        });
    }

    @Override
    public List<ShortLinkGroupCountQueryRespDTO> listGroupShortLinkCount(List<String> requestParam) {
        QueryWrapper<ShortLinkDO> queryWrapper = Wrappers.query(new ShortLinkDO())
                .select("gid as gid, count(*) as shortLinkCount")
                .in("gid", requestParam)
                .eq("enable_status", 0)
                .eq("del_flag", 0)
                .eq("del_time", 0L)
                .groupBy("gid");
        List<Map<String, Object>> shortLinkDOList = baseMapper.selectMaps(queryWrapper);
        return BeanUtil.copyToList(shortLinkDOList, ShortLinkGroupCountQueryRespDTO.class);
    }

    @SneakyThrows
    @Override
    public void restoreUrl(String shortUri, ServletRequest request, ServletResponse response) {
        String serverName = request.getServerName();
        String serverPort = Optional.of(request.getServerPort())
                .filter(each -> !Objects.equals(each, 80))
                .map(String::valueOf)
                .map(each -> ":" + each)
                .orElse("");
        String fullShortUrl = serverName + serverPort + "/" + shortUri;
        String originalLink = stringRedisTemplate.opsForValue().get(String.format(GOTO_SHORT_LINK_KEY, fullShortUrl));
        if (StrUtil.isNotBlank(originalLink)) {
            shortLinkStats(buildLinkStatsRecordAndSetUser(fullShortUrl, request, response));
            ((HttpServletResponse) response).sendRedirect(originalLink);
            return;
        }
        String gotoIsNullShortLink = stringRedisTemplate.opsForValue().get(String.format(GOTO_IS_NULL_SHORT_LINK_KEY, fullShortUrl));
        if (StrUtil.isNotBlank(gotoIsNullShortLink)) {
            ((HttpServletResponse) response).sendRedirect("/page/notfound");
            return;
        }
        RLock lock = redissonClient.getLock(String.format(LOCK_GOTO_SHORT_LINK_KEY, fullShortUrl));
        lock.lock();
        try {
            originalLink = stringRedisTemplate.opsForValue().get(String.format(GOTO_SHORT_LINK_KEY, fullShortUrl));
            if (StrUtil.isNotBlank(originalLink)) {
                shortLinkStats(buildLinkStatsRecordAndSetUser(fullShortUrl, request, response));
                ((HttpServletResponse) response).sendRedirect(originalLink);
                return;
            }
            gotoIsNullShortLink = stringRedisTemplate.opsForValue().get(String.format(GOTO_IS_NULL_SHORT_LINK_KEY, fullShortUrl));
            if (StrUtil.isNotBlank(gotoIsNullShortLink)) {
                ((HttpServletResponse) response).sendRedirect("/page/notfound");
                return;
            }
            if (!bloomMayContain(fullShortUrl)) {
                long retryAfter = bloomNegativeLookupBudget.retryAfterSeconds();
                if (retryAfter > 0) {
                    HttpServletResponse http = (HttpServletResponse) response;
                    http.setHeader("Retry-After", Long.toString(retryAfter));
                    http.setStatus(HttpServletResponse.SC_SERVICE_UNAVAILABLE);
                    return;
                }
            }
            LambdaQueryWrapper<ShortLinkGotoDO> linkGotoQueryWrapper = Wrappers.lambdaQuery(ShortLinkGotoDO.class)
                    .eq(ShortLinkGotoDO::getFullShortUrl, fullShortUrl);
            ShortLinkGotoDO shortLinkGotoDO = shortLinkGotoMapper.selectOne(linkGotoQueryWrapper);
            if (shortLinkGotoDO == null || !fullShortUrl.equals(shortLinkGotoDO.getFullShortUrl())) {
                stringRedisTemplate.opsForValue().set(String.format(GOTO_IS_NULL_SHORT_LINK_KEY, fullShortUrl), "-", 30, TimeUnit.MINUTES);
                ((HttpServletResponse) response).sendRedirect("/page/notfound");
                return;
            }
            LambdaQueryWrapper<ShortLinkDO> queryWrapper = Wrappers.lambdaQuery(ShortLinkDO.class)
                    .eq(ShortLinkDO::getGid, shortLinkGotoDO.getGid())
                    .eq(ShortLinkDO::getFullShortUrl, fullShortUrl)
                    .eq(ShortLinkDO::getDelFlag, 0)
                    .eq(ShortLinkDO::getEnableStatus, 0);
            ShortLinkDO shortLinkDO = baseMapper.selectOne(queryWrapper);
            if (shortLinkDO == null || !fullShortUrl.equals(shortLinkDO.getFullShortUrl())
                    || (shortLinkDO.getValidDate() != null && shortLinkDO.getValidDate().before(new Date()))) {
                stringRedisTemplate.opsForValue().set(String.format(GOTO_IS_NULL_SHORT_LINK_KEY, fullShortUrl), "-", 30, TimeUnit.MINUTES);
                ((HttpServletResponse) response).sendRedirect("/page/notfound");
                return;
            }
            stringRedisTemplate.opsForValue().set(
                    String.format(GOTO_SHORT_LINK_KEY, fullShortUrl),
                    shortLinkDO.getOriginUrl(),
                    LinkUtil.getLinkCacheValidTime(shortLinkDO.getValidDate()), TimeUnit.MILLISECONDS
            );
            shortLinkStats(buildLinkStatsRecordAndSetUser(fullShortUrl, request, response));
            ((HttpServletResponse) response).sendRedirect(shortLinkDO.getOriginUrl());
        } finally {
            lock.unlock();
        }
    }

    private boolean bloomMayContain(String fullShortUrl) {
        try {
            return shortUriCreateCachePenetrationBloomFilter.contains(fullShortUrl);
        } catch (IllegalStateException e) {
            if ("Bloom filter is not initialized!".equals(e.getMessage())) {
                return false;
            }
            throw e;
        }
    }

    private ShortLinkStatsRecordDTO buildLinkStatsRecordAndSetUser(String fullShortUrl, ServletRequest request, ServletResponse response) {
        HttpServletRequest httpRequest = (HttpServletRequest) request;
        Cookie[] cookies = httpRequest.getCookies();
        String visitor = cookies == null ? null : Arrays.stream(cookies)
                .filter(cookie -> "uv".equals(cookie.getName()))
                .map(Cookie::getValue)
                .filter(value -> StrUtil.isNotBlank(value) && value.length() <= 64)
                .findFirst()
                .orElse(null);
        if (visitor == null) {
            visitor = UUID.fastUUID().toString();
            Cookie cookie = new Cookie("uv", visitor);
            cookie.setMaxAge(60 * 60 * 24 * 30);
            cookie.setPath(fullShortUrl.substring(fullShortUrl.indexOf('/')));
            ((HttpServletResponse) response).addCookie(cookie);
        }
        String remoteAddr = LinkUtil.getActualIp(httpRequest);
        return ShortLinkStatsRecordDTO.builder()
                .fullShortUrl(fullShortUrl)
                .eventId(java.util.UUID.randomUUID().toString())
                .uv(visitor)
                .remoteAddr(remoteAddr)
                .os(LinkUtil.getOs(httpRequest))
                .browser(LinkUtil.getBrowser(httpRequest))
                .device(LinkUtil.getDevice(httpRequest))
                .network(LinkUtil.getNetwork(httpRequest))
                .currentDate(new Date())
                .build();
    }

    @Override
    public void shortLinkStats(ShortLinkStatsRecordDTO statsRecord) {
        if (statsRecord.getEventId() == null) {
            statsRecord.setEventId(java.util.UUID.randomUUID().toString());
        }
        Map<String, String> producerMap = Map.of("statsRecord", JSON.toJSONString(statsRecord));
        try {
            shortLinkStatsSaveProducer.send(producerMap);
        } catch (RuntimeException ex) {
            log.warn("访问统计未能写入 Redis Stream", ex);
        }
    }

    private void verificationWhitelist(String originUrl) {
        String domain = LinkUtil.requireHttpHost(originUrl);
        Boolean enable = gotoDomainWhiteListConfiguration.getEnable();
        if (enable == null || !enable) {
            return;
        }
        List<String> details = gotoDomainWhiteListConfiguration.getDetails();
        if (!details.contains(domain)) {
            throw new ClientException("演示环境为避免恶意攻击，请生成以下网站跳转链接：" + gotoDomainWhiteListConfiguration.getNames());
        }
    }
}
